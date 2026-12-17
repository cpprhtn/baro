"""자동 업데이트: baro publish(서명된 채널 인덱스) → 장비 update run. 관리자 없이 tmp 루트로 돌린다
(update install의 작업 등록·권한 강화는 관리자 E2E에서 확인)."""
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from baro import signing
from baro.applykit import make_kit
from baro.errors import BaroError
from baro.fleet import fleet
from baro.pack import pack
from baro.publish import publish, read_index
from baro.trust import make_statement

from test_pack_apply import fake_bundle

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="baro-apply.ps1은 Windows PowerShell 5.1 대상")


@pytest.fixture()
def env(tmp_path):
    keys = signing.keygen(tmp_path / "keys")
    kit = Path(make_kit(Path(keys["public_pem"]), tmp_path / "kit")["kit"])
    root = tmp_path / "dev" / "app"
    chan = tmp_path / "share" / "demo" / "all"
    reports = tmp_path / "share" / "status"
    reports.mkdir(parents=True)

    def pkg(version, **kw):
        b = fake_bundle(tmp_path / "b" / version, keys, version, **{k: v for k, v in kw.items() if k != "trust"})
        return Path(pack(b, tmp_path / "pkgs", trust_file=kw.get("trust"))["package"])

    def ps(*a):
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(kit / "baro-apply.ps1"), *map(str, a), "-Root", str(root), "-Json"], capture_output=True)
        out = p.stdout.decode("utf-8", "replace")
        return p.returncode, (json.loads(out[out.index("{"):]) if "{" in out else {"raw": out + p.stderr.decode("utf-8", "replace")})

    def run(*extra):
        return ps("update", "run", "-Channel", chan, *extra)

    def current():
        return (root / "current.txt").read_text(encoding="utf-8").strip()

    def state():
        return json.loads((root / "baro" / "update-state.json").read_text(encoding="utf-8-sig"))

    class E:
        pass
    e = E()
    e.__dict__.update(keys=keys, kit=kit, root=root, chan=chan, reports=reports, pkg=pkg, ps=ps, run=run,
                      current=current, state=state, key=Path(keys["private_key"]), tmp=tmp_path)
    assert ps("install", "-Package", pkg("1.0.0"))[0] == 0
    # update run은 다른 계정이 쓸 수 있는 루트를 거부한다. tmp는 PC마다 다른 그룹 권한이 붙어 있을 수 있어
    # 루트 권한을 나·SYSTEM·Administrators로 좁힌다(소유자라 관리자 권한 없이 가능).
    me = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout.split(",")[-1].strip().strip('"')
    subprocess.run(["icacls", str(root), "/inheritance:r", "/grant:r", f"*{me}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F",
                    "*S-1-5-32-544:(OI)(CI)F", "/Q"], check=True, capture_output=True)
    for child in root.iterdir():   # 하위는 루트 권한을 그대로 상속
        subprocess.run(["icacls", str(child), "/reset", "/T", "/C", "/Q"], check=True, capture_output=True)
    assert (root / "current.txt").read_text(encoding="utf-8").strip() == "1.0.0"
    return e


def test_publish_index_and_seq(env):
    r = publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    idx = read_index(Path(r["index"]))
    assert idx["version"] == "1.1.0" and idx["seq"] == 100 and (env.chan / "demo-1.1.0.zip").exists()
    with pytest.raises(BaroError, match="seq"):
        publish(env.pkg("1.2.0"), env.chan, env.key, seq=100)              # 단조 증가
    other = signing.keygen(env.tmp / "other")
    with pytest.raises(BaroError, match="서명"):
        publish(env.pkg("1.2.0"), env.chan, Path(other["private_key"]), seq=200)   # 패키지와 다른 키


def test_run_follows_signed_index_only(env):
    # 인덱스 없이 zip만 올리면 배포되지 않는다
    env.chan.mkdir(parents=True)
    shutil.copy(env.pkg("1.5.0"), env.chan)
    rc, j = env.run()
    assert rc == 0 and "인덱스가 없" in j["message"] and env.current() == "1.0.0", j["message"]

    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    log = env.root / "logs" / "baro-apply.log"
    rc, j = env.run()
    assert rc == 0 and env.current() == "1.1.0", j
    assert env.state()["last_seq"] == 100
    n = len(log.read_text(encoding="utf-8-sig").splitlines())
    rc, j = env.run()                                                   # 할 일 없음 → 로그 안 남김
    assert rc == 0 and "최신" in j["message"] and len(log.read_text(encoding="utf-8-sig").splitlines()) == n

    # 다른 키로 서명한 인덱스 → 11, 그대로
    old_index = (env.chan / "demo.channel.json").read_bytes()
    other = signing.keygen(env.tmp / "other")
    other_chan = env.tmp / "other-chan"
    b = fake_bundle(env.tmp / "ob", {"private_key": other["private_key"]}, "1.9.0")
    publish(Path(pack(b, env.tmp / "opkgs")["package"]), other_chan, Path(other["private_key"]), seq=999)
    shutil.copy(other_chan / "demo.channel.json", env.chan / "demo.channel.json")
    rc, j = env.run()
    assert rc == 11 and env.current() == "1.1.0"
    (env.chan / "demo.channel.json").write_bytes(old_index)

    # 재전송: 이미 본 seq보다 낮은 인덱스는 무시
    publish(env.pkg("1.2.0"), env.chan, env.key, seq=200)
    assert env.run()[0] == 0 and env.current() == "1.2.0"
    (env.chan / "demo.channel.json").write_bytes(old_index)            # seq 100(1.1.0) 되돌려 놓기
    rc, j = env.run()
    assert rc == 0 and "낮아 무시" in j["message"] and env.current() == "1.2.0"


def test_run_without_json_keeps_child_message_utf8(env):
    # SYSTEM 작업은 -Json 없이 돈다(콘솔 코드 페이지). 자식 apply의 UTF-8 메시지가 깨지지 않고 저장되어야 한다.
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(env.kit / "baro-apply.ps1"),
                        "update", "run", "-Channel", str(env.chan), "-Root", str(env.root), "-ReportTo", str(env.reports)],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)   # 새(보이지 않는) 콘솔 = 작업처럼 OEM 코드 페이지
    assert p.returncode == 0 and env.current() == "1.1.0", p.stdout.decode("utf-8", "replace")
    assert "적용 완료" in env.state()["last_result"]["message"], env.state()["last_result"]
    rep = json.loads(next(env.reports.glob("*.json")).read_text(encoding="utf-8"))
    assert "적용 완료" in rep["last_result"]["message"]


def test_rollback_hold_pause_and_report(env):
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    assert env.run("-ReportTo", env.reports)[0] == 0 and env.current() == "1.1.0"
    rc, j = env.ps("rollback")
    assert rc == 0 and env.current() == "1.0.0" and "보류" in j["message"]
    rc, j = env.run()
    assert rc == 0 and "보류" in j["message"] and env.current() == "1.0.0"   # 되돌린 버전을 다시 올리지 않음

    assert env.ps("update", "pause")[0] == 0
    publish(env.pkg("1.2.0"), env.chan, env.key, seq=200)
    rc, j = env.run()
    assert "일시 정지" in j["message"] and env.current() == "1.0.0"
    assert env.ps("update", "resume")[0] == 0
    assert env.run("-ReportTo", env.reports)[0] == 0 and env.current() == "1.2.0"   # 더 높은 새 버전은 받는다

    rep = list(env.reports.glob("*.json"))
    assert len(rep) == 1
    r = json.loads(rep[0].read_text(encoding="utf-8"))
    assert r["type"] == "baro-status" and r["current"] == "1.2.0" and r["channel_version"] == "1.2.0"
    publish(env.pkg("1.3.0"), env.chan, env.key, seq=300)
    f = fleet(env.reports, channel=env.chan)
    assert f["count"] == 1 and "뒤처짐" in f["rows"][0]["flags"]
    (env.reports / "junk.json").write_text("{not json", encoding="utf-8")
    assert len(fleet(env.reports)["bad_files"]) == 1


def test_bad_download_retry_and_manual_actions(env):
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    (env.chan / "demo-1.1.0.zip").write_bytes(b"corrupted")            # 인덱스와 해시가 다름
    rc, j = env.run()
    assert rc == 10 and env.current() == "1.0.0"
    a = list(env.state()["attempts"].values())[0]
    assert a["code"] == 10 and a["count"] == 1
    rc, j = env.run()
    assert rc == 0 and "재시도 대기" in j["message"]
    assert not list((env.root / "baro" / "incoming").glob("*"))

    # 신뢰 키 변경 문서가 든 패키지 → 무인 적용 안 함(18), 수동 조치로 남김
    other = signing.keygen(env.tmp / "k2")
    tf = env.tmp / "rot.trust.json"
    make_statement(env.key, tf, add=[Path(other["public_pem"])])
    publish(env.pkg("1.2.0", trust=tf), env.chan, env.key, seq=200)
    rc, j = env.run()
    assert rc == 18 and env.current() == "1.0.0" and env.state()["manual"]
    rc, j = env.run()
    assert rc == 0 and "거부" in j["message"]                          # 같은 seq는 다시 시도하지 않음

    # 데이터 스키마 상향 → 16 수동 조치
    publish(env.pkg("1.3.0", data_schema=2), env.chan, env.key, seq=300)
    rc, j = env.run()
    assert rc == 16 and env.current() == "1.0.0"


def test_window_downloads_but_defers_apply(env):
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    t = datetime.now() + timedelta(hours=2)
    win = f"{t:%H}:00-{(t + timedelta(hours=1)):%H}:00"
    rc, j = env.run("-Window", win)
    assert rc == 0 and "받아 두었" in j["message"] and env.current() == "1.0.0"
    assert (env.root / "baro" / "incoming" / "demo-1.1.0.zip").exists()
    rc, j = env.run()                                                   # 창 제한 없이 → 받아 둔 파일로 적용
    assert rc == 0 and env.current() == "1.1.0"
    assert not (env.root / "baro" / "incoming" / "demo-1.1.0.zip").exists()


def test_cleanup_skips_release_in_use_and_root_kit_refreshed(env):
    for v, s in (("1.1.0", 100), ("1.2.0", 200)):
        publish(env.pkg(v), env.chan, env.key, seq=s)
        assert env.run()[0] == 0
    # 1.0.0 폴더의 파일을 열어 둔 채로(실행 중 흉내) -Keep 1 apply → 그 폴더는 지우지 않고 경고
    held = env.root / "releases" / "1.0.0" / "site-packages" / "demo" / "data.bin"
    with open(held, "rb"):
        rc, j = env.ps("apply", "-Package", env.pkg("1.3.0"), "-Keep", "1")
        assert rc == 0 and any("사용 중" in w for w in j["warnings"]), j
        assert held.exists()
    # 새 키트로 apply하면 루트의 키트 사본도 그 키트로 바뀐다
    kit2 = Path(make_kit(Path(env.keys["public_pem"]), env.tmp / "kit2")["kit"])
    s = kit2 / "baro-apply.ps1"
    s.write_text(s.read_text(encoding="utf-8-sig") + "\n# kit2\n", encoding="utf-8-sig")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(s), "apply",
                    "-Package", str(env.pkg("1.4.0")), "-Root", str(env.root), "-Json"], capture_output=True, check=True)
    assert (env.root / "baro" / "baro-apply.ps1").read_bytes() == s.read_bytes()


def test_channel_binding_and_same_seq_conflict(env):
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    assert env.run()[0] == 0 and env.current() == "1.1.0"
    # 같은 seq(100)로 다른 패키지를 가리키는 인덱스(같은 키): 앞서 본 것을 유지하고 15로 알림
    other = env.tmp / "elsewhere" / "all"
    publish(env.pkg("1.2.0"), other, env.key, seq=100)
    shutil.copy(other / "demo-1.2.0.zip", env.chan)
    shutil.copy(other / "demo.channel.json", env.chan / "demo.channel.json")
    rc, j = env.run()
    assert rc == 15 and "같은데 패키지가 다릅니다" in j["message"] and env.current() == "1.1.0", j
    # 같은 키로 서명한 pilot 채널 인덱스를 all 폴더로 복사 → 다른 채널이라 받지 않음
    pilot = env.tmp / "share" / "demo" / "pilot"
    publish(env.pkg("1.3.0"), pilot, env.key, seq=900)
    shutil.copy(pilot / "demo-1.3.0.zip", env.chan)
    shutil.copy(pilot / "demo.channel.json", env.chan / "demo.channel.json")
    rc, j = env.run()
    assert rc == 15 and "다른 채널" in j["message"] and env.current() == "1.1.0", j


def test_window_validation_and_uninstall_without_task(env):
    for bad in ("25:00-04:00", "02:00-02:00", "2:00-04:00"):
        rc, j = env.run("-Window", bad)
        assert rc == 2, (bad, j)
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    assert env.run()[0] == 0
    rc, j = env.ps("update", "uninstall")          # 작업 없이 run만 쓴 루트: 관리자 아니어도 정리
    assert rc == 0 and not (env.root / "baro" / "update-state.json").exists(), j


def test_publish_and_index_hardening(env):
    from baro.publish import channel_name
    with pytest.raises(BaroError, match="양수"):
        publish(env.pkg("1.1.0"), env.chan, env.key, seq=0)
    with pytest.raises(BaroError, match="공유 안의 폴더"):
        channel_name(Path("C:/"))
    r = publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    assert read_index(Path(r["index"]))["channel"] == "all"
    (env.chan / "demo.channel.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(BaroError, match="덮어쓰지 않았습니다"):          # 깨진 인덱스를 낮은 seq로 덮어쓰지 않게
        publish(env.pkg("1.2.0"), env.chan, env.key, seq=200)
    assert signing.verify_blob(b"x", "not base64!!", "also bad") is False


def test_fleet_pubkey_and_sanitize(env):
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    rep = {"type": "baro-status", "app_id": "demo", "computer": "PC\x1b]52;c;evil\x07", "current": "1.0.0",
           "last_result": {"code": 0}, "failing": {"code": True, "count": "\x1b[2J" * 10}, "running": ["1.0.0"] * 1000}
    (env.reports / "pc1.json").write_text(json.dumps(rep), encoding="utf-8")
    (env.reports / "pc2.json").write_text(json.dumps({**rep, "current": "99999999999999"}), encoding="utf-8")
    f = fleet(env.reports, channel=env.chan)
    assert f["warnings"] and all("\x1b" not in json.dumps(r) for r in f["rows"])
    assert all(len(r["running"]) <= 20 for r in f["rows"])
    r1 = [r for r in f["rows"] if r["file"] == "pc1.json"][0]
    assert "뒤처짐" in r1["flags"] and r1["failing"]["code"] is None
    assert "버전 형식 오류" in [r for r in f["rows"] if r["file"] == "pc2.json"][0]["flags"]
    # --pubkey: 장비와 같은 키면 채널 버전을 쓰고, 다른 키로 서명된 인덱스는 무시
    assert fleet(env.reports, channel=env.chan, pubkeys=[Path(env.keys["public_pem"])])["rows"][0]["channel_version"] == "1.1.0"
    other = signing.keygen(env.tmp / "fk")
    assert fleet(env.reports, channel=env.chan, pubkeys=[Path(other["public_pem"])])["rows"][0]["channel_version"] is None


def test_owner_rights_ace_is_the_owner(env):
    # OWNER RIGHTS(S-1-3-4) 항목은 소유자에게 주는 권한이다. 소유자가 실행 계정이면 '다른 계정이 쓸 수 있음'이 아니다
    # (Python 3.13+의 Windows 임시 폴더, CI 러너에서 실측).
    subprocess.run(["icacls", str(env.root), "/grant", "*S-1-3-4:(OI)(CI)F", "/Q"], check=True, capture_output=True)
    publish(env.pkg("1.1.0"), env.chan, env.key, seq=100)
    rc, j = env.run()
    assert rc == 0 and env.current() == "1.1.0", j
