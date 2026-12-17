"""서버 모드 감독기(assets/baro_service.py)와 공통 부트스트랩·관리 명령 입구 시험.

감독기를 sys.executable로 직접 돌리고, 시험용 자식은 실제 번들과 같은 __baro_boot__를 import한다.
"""
import json
import os
import subprocess
import sys
import time
from importlib import resources
from pathlib import Path

import pytest

from baro.config import load_config
from baro.errors import BaroError

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="감독기는 Windows 전용(Job Object, msvcrt)")
SUP = Path(resources.files("baro").joinpath("assets/baro_service.py"))
# venv의 python.exe는 실제 인터프리터를 자식으로 띄우는 중계 프로세스라 부모 감시 시험이 흐려진다.
# 감독기와 시험용 자식은 표준 라이브러리만 쓰므로 기반 인터프리터로 돌린다(장비에서는 번들 python.exe).
PY = getattr(sys, "_base_executable", sys.executable)
BOOT = resources.files("baro").joinpath("assets/__baro_boot__.py").read_text(encoding="utf-8")

CHILDREN = {
    # 정상 서버 흉내: SIGINT(KeyboardInterrupt)로 끝나며 한글·cp949에 없는 문자를 출력
    "ok": """
import __baro_boot__, os, time
print("시작 한글 ✓ ☃ pid", os.getpid(), "data", os.environ["BARO_DATA_DIR"])
try:
    while True:
        time.sleep(0.1)
except KeyboardInterrupt:
    print("graceful-exit")
""",
    "crash": """
import __baro_boot__
print("crash now")
raise SystemExit(3)
""",
    "exit0": """
import __baro_boot__
print("done")
""",
    # 종료 요청을 무시하고 손자 프로세스를 띄움 → 시간 초과 시 트리 전체 종료 확인
    "stubborn": """
import __baro_boot__, os, signal, subprocess, sys, time
signal.signal(signal.SIGINT, lambda *a: print("ignored SIGINT"))
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open(os.path.join(os.environ["BARO_DATA_DIR"], "grandchild.pid"), "w").write(str(g.pid))
while True:
    time.sleep(0.1)
""",
    "spam": """
import __baro_boot__
for i in range(40000):
    print(f"line {i:06d} " + "x" * 90)
""",
}


def _alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


@pytest.fixture()
def env(tmp_path):
    app = tmp_path / "bundle" / "app"
    app.mkdir(parents=True)
    (app / "__baro_boot__.py").write_text(BOOT.replace("{app_id}", "demo"), encoding="utf-8")
    for name, code in CHILDREN.items():
        (app / f"{name}.py").write_text(code, encoding="utf-8")
    root = tmp_path / "root"

    def make(child: str, mode: str = "foreground", cfg: dict | None = None, extra: dict | None = None):
        e = dict(os.environ, BARO_SERVICE_ROOT=str(root),
                 BARO_SERVICE_CHILD=json.dumps([PY, "-u", str(app / f"{child}.py")]),
                 BARO_SERVICE_CONFIG=json.dumps(cfg or {}), **(extra or {}))
        e.pop("BARO_WATCH_PARENT", None)
        return [PY, str(SUP), mode], e

    return root, make


def _start(make, child, **kw):
    cmd, e = make(child, **kw)
    return subprocess.Popen(cmd, env=e, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _wait(pred, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = pred()
            if v:
                return v
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.1)
    return None


def _state(root):
    return json.loads((root / "run" / "service.json").read_text(encoding="utf-8"))


def _logs(root, prefix="service"):
    return "".join(p.read_text(encoding="utf-8") for p in sorted((root / "logs").glob(f"{prefix}-*.log")))


def _stop(root, nonce=None):
    nonce = nonce or _state(root)["nonce"]
    (root / "run" / "stop.request").write_text(json.dumps({"nonce": nonce}), encoding="utf-8")


def test_graceful_stop_and_utf8_log(env):
    root, make = env
    p = _start(make, "ok")
    assert _wait(lambda: _state(root)["status"] == "running" and "시작 한글" in _logs(root))
    _stop(root, nonce="wrong")                       # 다른 인스턴스용 요청은 무시
    time.sleep(1)
    assert p.poll() is None
    t = time.time()
    _stop(root)
    assert p.wait(15) == 0 and time.time() - t < 5
    log = _logs(root)
    assert "시작 한글 ✓ ☃" in log and "graceful-exit" in log and "정상 종료" in log
    assert str(root / "data") in log                 # 자식의 데이터 경로 = root\data
    assert _state(root)["status"] == "stopped"


def test_single_instance(env):
    root, make = env
    p1 = _start(make, "ok")
    assert _wait(lambda: _state(root)["status"] == "running")
    p2 = _start(make, "ok")
    assert p2.wait(10) == 0 and "이미 실행 중" in p2.stderr.read().decode("utf-8")
    _stop(root)
    assert p1.wait(15) == 0


def test_maintenance_lock_blocks_start(env):
    root, make = env
    (root / "run").mkdir(parents=True)
    lock = root / "run" / "maintenance.lock"
    ps = subprocess.Popen(["powershell", "-NoProfile", "-Command",
                           f"$f=[IO.File]::Open('{lock}','OpenOrCreate','ReadWrite','None'); Start-Sleep 15"])
    assert _wait(lambda: lock.exists(), 10)
    time.sleep(1)
    p = _start(make, "ok")
    assert p.wait(10) == 0 and "업데이트 중" in p.stderr.read().decode("utf-8")
    ps.kill()


def test_restart_with_backoff_then_stop(env):
    root, make = env
    p = _start(make, "crash")
    assert _wait(lambda: _state(root)["restarts"] >= 2, 15)
    _stop(root)
    assert p.wait(15) == 0
    assert _logs(root).count("crash now") >= 2


def test_on_failure_does_not_restart_clean_exit(env):
    root, make = env
    p = _start(make, "exit0", cfg={"restart": "on-failure"})
    assert p.wait(15) == 0
    assert "다시 띄우지 않습니다" in _logs(root) and _state(root)["restarts"] == 0


def test_timeout_kills_whole_tree(env):
    root, make = env
    p = _start(make, "stubborn", cfg={"stop_timeout": 2})
    gpid = _wait(lambda: int((root / "data" / "grandchild.pid").read_text()))
    assert gpid and _alive(gpid)
    _stop(root)
    assert p.wait(20) == 0
    assert "트리를 종료" in _logs(root)
    assert _wait(lambda: not _alive(gpid), 10)        # 손자까지 정리


def test_parent_death_stops_supervisor(env):
    root, make = env
    cmd, e = make("ok")
    e["BARO_WATCH_PARENT"] = "1"
    parent = subprocess.Popen([PY, "-c",
                               "import subprocess,sys,json,time; subprocess.Popen(json.loads(sys.argv[1])); time.sleep(120)",
                               json.dumps(cmd)], env=e)
    assert _wait(lambda: _state(root)["status"] == "running")
    sup_pid = _state(root)["pid"]
    parent.kill()
    assert _wait(lambda: not _alive(sup_pid), 15)
    assert "부모 프로세스" in _logs(root) and "graceful-exit" in _logs(root)


def test_once_records_result_and_job_lock(env):
    root, make = env
    cmd, e = make("crash", mode="once")
    r = subprocess.run(cmd, env=e, capture_output=True)
    assert r.returncode == 3
    last = json.loads((root / "run" / "last-job.json").read_text(encoding="utf-8"))
    assert last["exit_code"] == 3 and last["status"] == "finished"
    assert "crash now" in _logs(root, "job")


def test_log_parts_and_day_cap(env):
    root, make = env
    p = _start(make, "spam", cfg={"log_part_mb": 1, "log_day_mb": 2, "restart": "on-failure"})
    assert p.wait(60) == 0
    parts = sorted((root / "logs").glob("service-*.log"))
    nums = [int(x.name.rsplit(".", 2)[-2]) for x in parts]
    total = sum(x.stat().st_size for x in parts)
    assert min(nums) > 1                              # 오래된 조각이 지워짐
    assert total <= 3 * 2**20                         # 하루 상한(2MB) + 쓰는 중인 조각
    assert "line 039999" in _logs(root)               # 최근 기록은 남음


# ---------------------------------------------------------------- 설정·관리 명령

def _cfg(tmp_path, extra_tool="", scripts=""):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="1.0.0"\n' + scripts +
        '[tool.baro]\npython="3.14.10"\nentry="demo.app:main"\nprofile="service"\n' + extra_tool, encoding="utf-8")
    return load_config(tmp_path)


def test_config_args_commands_service(tmp_path):
    c = _cfg(tmp_path, 'args = ["--port", "8000"]\n[tool.baro.service]\nhealth_url = "http://127.0.0.1:8000/health"\n'
                       'pre_start = ["demo-manage", "migrate"]\nstop_timeout = 5\n',
             '[project.scripts]\ndemo-manage = "demo.manage:main"\n')
    assert c.args == ["--port", "8000"] and c.commands == {"demo-manage": "demo.manage:main"}
    assert c.service["stop_timeout"] == 5 and c.service["restart"] == "always" and c.service["health_status"] == [200, 399]


@pytest.mark.parametrize("tool", [
    '[tool.baro.service]\nhealth_url = "http://10.1.2.3/health"\n',   # 이 PC가 아닌 주소
    '[tool.baro.service]\npre_start = ["nope", "migrate"]\n',            # 없는 명령
    '[tool.baro.service]\nrestart = "never"\n',
    '[tool.baro.service]\nbogus = 1\n',
    'args = "--port 8000"\n',
])
def test_config_service_rejects(tmp_path, tool):
    with pytest.raises(BaroError):
        _cfg(tmp_path, tool)


def test_cmd_entry_dispatch(tmp_path):
    """__baro_cmd__.py: 명령 이름 → module:func, -m 모듈, 모르는 명령은 2."""
    app = tmp_path / "bundle" / "app"
    app.mkdir(parents=True)
    (app / "__baro_boot__.py").write_text(BOOT.replace("{app_id}", "demo"), encoding="utf-8")
    cmd_src = resources.files("baro").joinpath("assets/__baro_cmd__.py").read_text(encoding="utf-8")
    (app / "__baro_cmd__.py").write_text(
        cmd_src.replace("COMMANDS: dict = {}", "COMMANDS: dict = {'hello': 'hellomod:main'}", 1), encoding="utf-8")
    (app / "hellomod.py").write_text("import sys\ndef main():\n    print('hello', sys.argv[1:])\n    return 7\n", encoding="utf-8")
    run = lambda *a: subprocess.run([sys.executable, "-B", str(app / "__baro_cmd__.py"), *a], capture_output=True,
                                    env=dict(os.environ, BARO_DATA=str(tmp_path / "data")))
    r = run("hello", "a", "b")
    assert r.returncode == 7 and b"hello ['a', 'b']" in r.stdout
    r = run("-m", "hellomod")
    assert r.returncode == 0
    assert run("nope").returncode == 2


def test_generated_entry_files_compile(tmp_path):
    """build가 번들에 쓰는 진입점·부트스트랩·명령·감독기가 문법상 올바른지(생성 코드 회귀 방지)."""
    from baro import layout
    (tmp_path / "proj").mkdir()
    cfg = _cfg(tmp_path / "proj", 'args = ["--port", "8000"]\n', '[project.scripts]\ndemo-manage = "demo.manage:main"\n')
    bundle = tmp_path / "bundle"
    layout.write_entry(cfg, bundle)
    names = sorted(p.name for p in (bundle / "app").iterdir())
    assert names == ["__baro_boot__.py", "__baro_cmd__.py", "__baro_main__.py", "__baro_service__.py"]
    for p in (bundle / "app").iterdir():
        compile(p.read_text(encoding="utf-8"), str(p), "exec")
    main = (bundle / "app" / "__baro_main__.py").read_text(encoding="utf-8")
    assert "ARGS = ['--port', '8000']" in main and "from demo.app import main as _entry" in main
    assert "'demo-manage': 'demo.manage:main'" in (bundle / "app" / "__baro_cmd__.py").read_text(encoding="utf-8")


def test_device_scripts_parse_in_powershell(tmp_path):
    """장비 쪽 스크립트를 키트와 같은 UTF-8 BOM으로 저장해 PowerShell 5.1 파서로 검사."""
    for name in ("baro-apply.ps1", "baro-service.ps1", "baro-update.ps1"):
        src = resources.files("baro").joinpath(f"assets/{name}").read_text(encoding="utf-8-sig")
        f = tmp_path / name
        f.write_text(src, encoding="utf-8-sig")
        ps = ("$t=$null; $e=$null; $null=[System.Management.Automation.Language.Parser]::ParseFile('" + str(f) +
              "',[ref]$t,[ref]$e); if ($e.Count) { $e | % { $_.Message + ' @ ' + $_.Extent.StartLineNumber }; exit 1 }")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)
        assert r.returncode == 0, (name, r.stdout.decode("utf-8", "replace"))


def test_state_write_survives_reader_and_odd_log_names(tmp_path, monkeypatch):
    # 읽는 쪽이 삭제 공유 없이 service.json을 열고 있으면 os.replace가 실패한다 → 감독기가 죽지 않고 False
    import importlib.util
    monkeypatch.setenv("BARO_SERVICE_ROOT", str(tmp_path))
    spec = importlib.util.spec_from_file_location("baro_service_under_test", SUP)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    p = tmp_path / "service.json"
    assert m.write_json(p, {"a": 1})
    with open(p, "rb"):                      # Python open = FILE_SHARE_READ|WRITE (DELETE 없음)
        assert m.write_json(p, {"a": 2}) is False
    assert m.write_json(p, {"a": 3}) and json.loads(p.read_text(encoding="utf-8"))["a"] == 3
    # 손으로 만든 다른 이름의 로그 파일이 있어도 조각 번호 계산이 죽지 않는다
    (tmp_path / "logs").mkdir(exist_ok=True)
    (tmp_path / "logs" / "service-20260101.foo.log").write_text("x", encoding="utf-8")
    (tmp_path / "logs" / "service-20260101.0002.log").write_text("x", encoding="utf-8")
    sink = m.LogSink("service", dict(m.DEFAULTS), echo=False)
    assert [q.name for q in sink._parts("20260101")] == ["service-20260101.0002.log"]
    sink._open("20260101")
    sink.close()
