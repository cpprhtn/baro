"""pack·apply-kit 단위 테스트와, 장비 쪽 baro-apply.ps1 통합 테스트(Windows 전용)."""
import base64
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from baro import manifest, signing
from baro.applykit import make_kit
from baro.config import load_config
from baro.errors import BaroError
from baro.pack import pack


def fake_bundle(root: Path, keys: dict, version: str, app_id: str = "demo", data_schema: int = 1,
                extra: dict | None = None) -> Path:
    """런타임 없는 작은 번들(헬스체크 none). 실제 baro build 출력과 같은 manifest 형식."""
    b = root / f"{app_id}-{version}"
    files = {"app/version.txt": version, "site-packages/demo/__init__.py": f"V = '{version}'\n",
             "site-packages/demo/data.bin": "x" * 1000, **(extra or {})}
    for rel, text in files.items():
        p = b / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    m = {"schema_version": 1, "app_id": app_id, "version": version, "health": {"type": "none"},
         "data_schema": data_schema,
         "files": {k: v["sha256"] for k, v in manifest.collect_files(b).items()}}
    data = manifest.write_manifest(b, m)
    (b / "manifest.sig").write_text(signing.sign(data, Path(keys["private_key"])), encoding="ascii")
    return b


@pytest.fixture()
def keys(tmp_path):
    return signing.keygen(tmp_path / "keys")


# ------------------------------------------------------------ 단위

def test_pack_is_deterministic_and_complete(tmp_path, keys):
    b = fake_bundle(tmp_path, keys, "1.0.0")
    r1 = pack(b, tmp_path / "o1", Path(keys["public_pem"]))
    r2 = pack(b, tmp_path / "o2")
    assert r1["sha256"] == r2["sha256"]
    names = zipfile.ZipFile(r1["package"]).namelist()
    assert names[:2] == ["manifest.json", "manifest.sig"]
    assert set(names[2:]) == set(json.loads((b / "manifest.json").read_text())["files"])


def test_pack_refuses_unsigned_modified_or_wrong_key(tmp_path, keys):
    b = fake_bundle(tmp_path, keys, "1.0.0")
    other = signing.keygen(tmp_path / "other")
    with pytest.raises(BaroError) as e:
        pack(b, tmp_path / "o", Path(other["public_pem"]))
    assert e.value.kind == "signature"
    (b / "app" / "version.txt").write_text("changed")
    with pytest.raises(BaroError) as e:
        pack(b, tmp_path / "o")
    assert e.value.kind == "verify"
    (b / "manifest.sig").unlink()
    with pytest.raises(BaroError) as e:
        pack(b, tmp_path / "o")
    assert e.value.kind == "signature"


def test_cng_blob_matches_keygen(tmp_path, keys):
    assert signing.cng_blob_from_pem(Path(keys["public_pem"])) == Path(keys["public_cng_blob"]).read_text()
    blob = base64.b64decode(signing.cng_blob_from_pem(Path(keys["public_pem"])))
    assert blob[:4] == b"ECS1" and len(blob) == 72


def test_apply_kit_contents(tmp_path, keys):
    r = make_kit(Path(keys["public_pem"]), tmp_path / "kit")
    kit = Path(r["kit"])
    assert r["files"] == ["README.txt", "baro-apply.cmd", "baro-apply.ps1", "baro-pubkey.b64", "baro-service.ps1", "baro-update.ps1"]
    assert kit.joinpath("baro-service.ps1").read_bytes()[:3] == b"\xef\xbb\xbf"
    assert kit.joinpath("baro-apply.ps1").read_bytes()[:3] == b"\xef\xbb\xbf"  # PS 5.1용 BOM
    assert kit.joinpath("baro-pubkey.b64").read_text().split() == [Path(keys["public_cng_blob"]).read_text()]
    assert r["key_ids"] == [keys["key_id"]]
    with pytest.raises(BaroError):
        make_kit(Path(keys["public_pem"]), kit)  # 기존 키트를 덮어쓰지 않는다


@pytest.mark.parametrize("tool, field", [
    ('health = "bad health"', "health"),
    ("data_schema = 0", "data_schema"),
    ('app_id = "a b"', "app_id"),
])
def test_config_new_fields_validated(tmp_path, tool, field):
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname="demo"\nversion="1.0.0"\n[tool.baro]\npython="3.14.10"\nentry="demo:main"\nprofile="job"\n{tool}\n',
        encoding="utf-8")
    with pytest.raises(BaroError) as e:
        load_config(tmp_path)
    assert field in e.value.message


def test_config_version_must_be_numeric(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="1.0.0rc1"\n[tool.baro]\npython="3.14.10"\nentry="demo:main"\nprofile="job"\n',
        encoding="utf-8")
    with pytest.raises(BaroError) as e:
        load_config(tmp_path)
    assert "version" in e.value.message


def test_health_spec(tmp_path):
    base = '[project]\nname="demo"\nversion="1.0.0"\n[tool.baro]\npython="3.14.10"\nentry="demo.app:main"\nprofile="job"\n'
    for extra, spec in [("", {"type": "import", "module": "demo.app"}), ('health="none"', {"type": "none"}),
                        ('health="demo.hc:check"', {"type": "call", "module": "demo.hc", "function": "check"})]:
        (tmp_path / "pyproject.toml").write_text(base + extra + "\n", encoding="utf-8")
        assert load_config(tmp_path).health_spec == spec


# ------------------------------------------------------------ 장비 쪽 통합 (Windows)

@pytest.mark.skipif(sys.platform != "win32", reason="baro-apply.ps1은 Windows PowerShell 5.1 대상")
def test_apply_script_end_to_end(tmp_path, keys):
    kit = Path(make_kit(Path(keys["public_pem"]), tmp_path / "kit")["kit"])
    root = tmp_path / "dev" / "app"
    pk = {v: Path(pack(fake_bundle(tmp_path / "b", keys, v, data_schema=s), tmp_path / "pkgs")["package"])
          for v, s in (("1.0.0", 1), ("1.1.0", 1), ("1.2.0", 2))}
    other_app = Path(pack(fake_bundle(tmp_path / "b", keys, "9.0.0", app_id="other"), tmp_path / "pkgs")["package"])

    def ps(*a):
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(kit / "baro-apply.ps1"), *map(str, a), "-Root", str(root), "-Json"],
                           capture_output=True)
        out = p.stdout.decode("utf-8")
        return p.returncode, json.loads(out[out.index("{"):])

    def current():
        return (root / "current.txt").read_text(encoding="utf-8").strip()

    assert ps("install", "-Package", pk["1.0.0"])[0] == 0 and current() == "1.0.0"
    assert (root / "launch.cmd").exists() and (root / "baro" / "baro-apply.ps1").exists()
    assert ps("install", "-Package", pk["1.1.0"])[0] == 17           # 이미 설치됨
    assert ps("apply", "-Package", pk["1.1.0"])[0] == 0 and current() == "1.1.0"
    assert ps("apply", "-Package", pk["1.0.0"])[0] == 12             # 다운그레이드
    assert ps("apply", "-Package", other_app)[0] == 15               # 다른 앱

    # 해시까지 맞춘 변조(서명 그대로) → 11
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(pk["1.2.0"]) as zi, zipfile.ZipFile(evil, "w") as zo:
        m = json.loads(zi.read("manifest.json"))
        m["files"]["app/version.txt"] = hashlib.sha256(b"EVIL").hexdigest()
        for it in zi.infolist():
            data = zi.read(it)
            if it.filename == "manifest.json":
                data = json.dumps(m).encode()
            elif it.filename == "app/version.txt":
                data = b"EVIL"
            zo.writestr(it, data)
    assert ps("apply", "-Package", evil)[0] == 11 and current() == "1.1.0"

    rc, j = ps("apply", "-Package", pk["1.2.0"])
    assert rc == 0 and current() == "1.2.0" and any("스키마" in w for w in j["warnings"])
    assert ps("rollback")[0] == 16 and current() == "1.2.0"           # 스키마 하향 롤백 거부
    assert ps("rollback", "-Force")[0] == 0 and current() == "1.1.0"
    assert ps("verify")[0] == 0
    (root / "releases" / "1.1.0" / "app" / "version.txt").write_text("tampered")
    assert ps("verify")[0] == 10
    rc, j = ps("status")
    assert rc == 0 and j["to"] == "1.1.0" and j["language_mode"] == "FullLanguage"
    log = (root / "logs" / "baro-apply.log").read_text(encoding="utf-8-sig").strip().splitlines()
    assert len(log) >= 9 and json.loads(log[-1])["action"] == "verify"


@pytest.mark.skipif(sys.platform != "win32", reason="baro-apply.ps1은 Windows PowerShell 5.1 대상")
def test_apply_script_extra_files_and_version_spelling(tmp_path, keys):
    """매니페스트에 없는 파일(끼워 넣은 .pth·숨김 DLL)도 변조로 본다. 1.1과 1.1.0은 같은 버전."""
    kit = Path(make_kit(Path(keys["public_pem"]), tmp_path / "kit")["kit"])
    root = tmp_path / "dev" / "app"
    pk = {v: Path(pack(fake_bundle(tmp_path / "b", keys, v), tmp_path / "pkgs")["package"])
          for v in ("1.0.0", "1.1.0", "1.1", "1.1.0.1")}

    def ps(*a):
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(kit / "baro-apply.ps1"), *map(str, a), "-Root", str(root), "-Json"],
                           capture_output=True)
        out = p.stdout.decode("utf-8")
        return p.returncode, json.loads(out[out.index("{"):])

    assert ps("install", "-Package", pk["1.0.0"])[0] == 0
    assert ps("apply", "-Package", pk["1.1.0"])[0] == 0

    rc, j = ps("apply", "-Package", pk["1.1"])                       # 표기만 다른 같은 버전
    assert rc == 12 and "같은 버전" in j["message"]

    # 롤백 대상에 .pth를 끼워 넣으면 롤백 거부
    (root / "releases" / "1.0.0" / "site-packages" / "evil.pth").write_text("import os\n", encoding="utf-8")
    rc, j = ps("rollback")
    assert rc == 10 and "evil.pth" in j["message"]
    assert (root / "current.txt").read_text(encoding="utf-8").strip() == "1.1.0"

    # 현재 버전에 숨김 DLL → verify 실패
    assert ps("verify")[0] == 0
    dll = root / "releases" / "1.1.0" / "app" / "hidden.dll"
    dll.write_bytes(b"MZ")
    subprocess.run(["attrib", "+h", str(dll)], check=True)
    rc, j = ps("verify")
    assert rc == 10 and "hidden.dll" in j["message"]
    dll.unlink()
    assert ps("verify")[0] == 0

    assert ps("apply", "-Package", pk["1.1.0.1"])[0] == 0              # 4자리 버전은 더 높다


@pytest.mark.skipif(sys.platform != "win32", reason="baro-apply.ps1은 Windows PowerShell 5.1 대상")
def test_state_files_are_validated(tmp_path, keys):
    """current.txt·pending.json 값은 경로가 되므로 버전 형식만 받는다(PowerShell과 루트 cmd 둘 다)."""
    kit = Path(make_kit(Path(keys["public_pem"]), tmp_path / "kit")["kit"])
    root = tmp_path / "dev" / "app"
    pk = {v: Path(pack(fake_bundle(tmp_path / "b", keys, v), tmp_path / "pkgs")["package"]) for v in ("1.0.0", "1.1.0")}

    def ps(*a):
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(kit / "baro-apply.ps1"), *map(str, a), "-Root", str(root), "-Json"],
                           capture_output=True)
        out = p.stdout.decode("utf-8")
        return p.returncode, json.loads(out[out.index("{"):])

    rc, j = ps("install", "-Package", pk["1.0.0"])
    assert rc == 0 and j["trust_keys"] == [keys["key_id"]] and keys["key_id"] in j["message"]
    assert ps("apply", "-Package", pk["1.1.0"])[0] == 0
    cur = root / "current.txt"

    # current.txt가 다른 곳을 가리키면: PowerShell은 17, 루트 cmd는 그 위치의 파일을 실행하지 않고 17
    planted = root.parent / "evil"
    planted.mkdir()
    marker = tmp_path / "pwned.txt"
    (planted / "launch.cmd").write_text(f'@echo pwned> "{marker}"\r\n', encoding="ascii")
    cur.write_text("..\\..\\evil", encoding="ascii")
    rc, j = ps("apply", "-Package", pk["1.1.0"])
    assert rc == 17 and "current.txt" in j["message"]
    assert ps("status")[0] == 17
    for script in ("launch.cmd", "run.cmd", "launch-job.cmd"):
        r = subprocess.run(["cmd", "/c", str(root / script)], capture_output=True)
        assert r.returncode == 17, script
    assert not marker.exists()
    cur.write_text("1.1.0", encoding="ascii")
    assert ps("verify")[0] == 0

    # pending.json: 형식이 아니거나 없는 버전이면 복구하지 않고 17, current는 그대로, 파일은 남김
    pending = root / "pending.json"
    for bad in ('{"from": "..\\\\..\\\\evil", "to": "1.1.0"}', '{"from": "0.9.0", "to": "1.1.0"}'):
        pending.write_text(bad, encoding="utf-8")
        rc, j = ps("recover")
        assert rc == 17 and pending.exists() and cur.read_text(encoding="ascii").strip() == "1.1.0", bad
    pending.write_text('{"from": "1.0.0", "to": "1.1.0"}', encoding="utf-8")
    assert ps("recover")[0] == 0 and not pending.exists()
    assert cur.read_text(encoding="utf-8").strip() == "1.0.0"


def test_keygen_password_protects_private_key(tmp_path, monkeypatch):
    monkeypatch.setenv(signing.PASSWORD_ENV, "correct horse")
    signing._KEY_CACHE.clear()
    r = signing.keygen(tmp_path / "k", password=True)
    pem = Path(r["private_key"]).read_bytes()
    assert b"ENCRYPTED" in pem and r["encrypted"] is True
    sig = signing.sign(b"data", Path(r["private_key"]))
    assert signing.verify(b"data", sig, Path(r["public_pem"]))

    signing._KEY_CACHE.clear()
    monkeypatch.setenv(signing.PASSWORD_ENV, "wrong")
    with pytest.raises(BaroError, match="암호가 틀렸거나"):
        signing.sign(b"data", Path(r["private_key"]))

    signing._KEY_CACHE.clear()
    monkeypatch.delenv(signing.PASSWORD_ENV)
    monkeypatch.setattr(sys, "stdin", None)
    with pytest.raises(BaroError) as e:
        signing.sign(b"data", Path(r["private_key"]))
    assert signing.PASSWORD_ENV in e.value.hint
    signing._KEY_CACHE.clear()
