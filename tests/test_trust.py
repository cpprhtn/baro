"""신뢰 키 교체: baro trust 문서 생성과 장비 쪽 baro-apply.ps1의 키 추가·폐기·재전송 거부."""
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from baro import signing, trust
from baro.applykit import make_kit
from baro.errors import BaroError
from baro.pack import pack
from test_pack_apply import fake_bundle


@pytest.fixture()
def ks(tmp_path):
    return {n: signing.keygen(tmp_path / "keys", n) for n in ("a", "b", "c")}


def test_key_id_matches_between_pem_and_blob(ks):
    a = ks["a"]
    assert signing.key_id(signing.cng_blob_from_pem(Path(a["public_pem"]))) == a["key_id"]
    assert signing.key_id(signing.public_key_of(Path(a["private_key"]))) == a["key_id"] and len(a["key_id"]) == 16


def test_statement_roundtrip_and_tamper(tmp_path, ks):
    out = tmp_path / "rot.trust.json"
    r = trust.make_statement(Path(ks["a"]["private_key"]), out, add=[Path(ks["b"]["public_pem"])],
                             revoke=[ks["c"]["key_id"]], seq=5)
    st = trust.read_statement(out)
    assert (st["signer"], st["seq"], st["add"][0]["id"], st["revoke"]) == (ks["a"]["key_id"], 5, ks["b"]["key_id"], [ks["c"]["key_id"]])
    assert r["add"] == [ks["b"]["key_id"]]
    env = json.loads(out.read_text())
    env["payload"] = env["payload"][:-8] + "AAAAAAA="   # 내용 변조
    out.write_text(json.dumps(env))
    with pytest.raises(BaroError):
        trust.read_statement(out)


def test_statement_usage_errors(tmp_path, ks):
    k = Path(ks["a"]["private_key"])
    with pytest.raises(BaroError):
        trust.make_statement(k, tmp_path / "x.json")                       # 아무것도 안 바꿈
    with pytest.raises(BaroError):
        trust.make_statement(k, tmp_path / "y.json", revoke=["not-a-key-id"])
    with pytest.raises(BaroError):                                         # 같은 키 추가+폐기
        trust.make_statement(k, tmp_path / "z.json", add=[Path(ks["b"]["public_pem"])], revoke=[ks["b"]["key_id"]])


def test_pack_embeds_statement(tmp_path, ks):
    keys_a = {"private_key": ks["b"]["private_key"]}
    b = fake_bundle(tmp_path, keys_a, "1.0.0")
    st = tmp_path / "rot.trust.json"
    trust.make_statement(Path(ks["a"]["private_key"]), st, add=[Path(ks["b"]["public_pem"])], seq=1)
    r = pack(b, tmp_path / "o", trust_file=st)
    names = zipfile.ZipFile(r["package"]).namelist()
    assert trust.ENTRY_NAME in names and r["trust"]["add"] == [ks["b"]["key_id"]]
    other = tmp_path / "other.trust.json"
    trust.make_statement(Path(ks["a"]["private_key"]), other, add=[Path(ks["c"]["public_pem"])], app_id="other-app", seq=2)
    with pytest.raises(BaroError):
        pack(b, tmp_path / "o2", trust_file=other)


def test_kit_with_multiple_keys(tmp_path, ks):
    r = make_kit([Path(ks["a"]["public_pem"]), Path(ks["b"]["public_pem"]), Path(ks["a"]["public_pem"])], tmp_path / "kit")
    assert r["key_ids"] == [ks["a"]["key_id"], ks["b"]["key_id"]]       # 중복 제거
    assert len(Path(r["kit"], "baro-pubkey.b64").read_text().split()) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="baro-apply.ps1은 Windows PowerShell 5.1 대상")
def test_device_key_rotation_end_to_end(tmp_path, ks):
    A, B, C = ks["a"], ks["b"], ks["c"]
    kit = Path(make_kit(Path(A["public_pem"]), tmp_path / "kit")["kit"])
    root = tmp_path / "dev" / "app"
    pk = lambda v, key, **kw: Path(pack(fake_bundle(tmp_path / f"b-{v}", {"private_key": key["private_key"]}, v),
                                        tmp_path / f"p-{v}", **kw)["package"])

    def st(name, signer, seq, add=(), revoke=(), app_id="*"):
        p = tmp_path / f"{name}.trust.json"
        trust.make_statement(Path(signer["private_key"]), p, add=[Path(k["public_pem"]) for k in add],
                             revoke=[k["key_id"] for k in revoke], seq=seq, app_id=app_id)
        return p

    def ps(*a):
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(kit / "baro-apply.ps1"), *map(str, a), "-Root", str(root), "-Json"], capture_output=True)
        out = p.stdout.decode("utf-8")
        return p.returncode, json.loads(out[out.index("{"):])

    def trusted():
        return ps("status")[1]["trust"]

    assert ps("install", "-Package", pk("1.0.0", A))[0] == 0
    t = trusted()
    assert t["source"] == "trust.json" and t["keys"] == [A["key_id"]] and t["seq"] == 0

    assert ps("apply", "-Package", pk("1.1.0", B))[0] == 11                    # 아직 B를 안 믿음
    assert ps("trust", "-Package", st("forged", C, 1, add=[C]))[0] == 11        # 믿지 않는 C가 서명한 문서

    rc, j = ps("trust", "-Package", st("addB", A, 10, add=[B]))
    assert rc == 0 and j["trust_change"]["added"] == [B["key_id"]]
    assert ps("trust", "-Package", tmp_path / "addB.trust.json")[0] == 0       # 같은 문서 재적용 = 변화 없음
    assert ps("trust", "-Package", st("old", A, 9, add=[C]))[0] == 18           # 지난 순번(재전송)
    rc, j = ps("apply", "-Package", pk("1.1.0", B))
    assert rc == 0 and j["signer"] == B["key_id"]

    # 새 키 C로 서명한 패키지 + B가 서명한 "C 추가, A 폐기" 문서를 함께 → 한 번에 적용
    rc, j = ps("apply", "-Package", pk("1.2.0", C, trust_file=st("rotate", B, 11, add=[C], revoke=[A])))
    assert rc == 0 and j["signer"] == C["key_id"], j
    t = trusted()
    assert set(t["keys"]) == {B["key_id"], C["key_id"]} and t["revoked"] == [A["key_id"]] and t["seq"] == 11

    assert ps("apply", "-Package", pk("1.3.0", A))[0] == 11                    # 폐기된 키
    rc, j = ps("rollback", "-Version", "1.0.0")                                 # A로 서명된 버전으로 롤백 거부
    assert rc == 11 and "폐기" in j["message"]
    assert ps("trust", "-Package", st("readdA", B, 12, add=[A]))[0] == 18       # 폐기 키 재추가 거부
    assert ps("trust", "-Package", st("killall", B, 13, revoke=[B, C]))[0] == 18  # 전부 폐기 거부
    assert ps("trust", "-Package", st("otherapp", B, 14, add=[A], app_id="other"))[0] == 18
    assert ps("rollback", "-Version", "1.1.0")[0] == 0                          # B로 서명된 버전은 가능
    assert ps("verify")[0] == 0
