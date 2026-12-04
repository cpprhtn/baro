"""[tool.baro] utf8_mode: 번들 python을 실행하는 곳마다 -X utf8이 붙는지."""
import json
import subprocess
import sys

import pytest

from baro import layout
from baro.config import load_config
from baro.errors import BaroError


def _cfg(d, extra="", profile="job"):
    d.mkdir(parents=True, exist_ok=True)
    (d / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0"\n[project.scripts]\ndemo-cmd = "demo.m:cmd"\n'
        f'[tool.baro]\npython = "3.14.10"\nentry = "demo.m:main"\nprofile = "{profile}"\n' + extra, encoding="utf-8")
    return load_config(d)


def test_config_utf8_mode(tmp_path):
    assert _cfg(tmp_path / "a").utf8_mode is False
    assert _cfg(tmp_path / "a").python_flags == []
    c = _cfg(tmp_path / "b", "utf8_mode = true\n")
    assert c.utf8_mode is True and c.python_flags == ["-X", "utf8"]
    with pytest.raises(BaroError, match="utf8_mode"):
        _cfg(tmp_path / "c", 'utf8_mode = "yes"\n')


@pytest.mark.parametrize("profile, exe", [("gui", "pythonw.exe"), ("job", "python.exe")])
def test_layout_writes_flags(tmp_path, profile, exe):
    on = tmp_path / "on"
    layout.write_entry(_cfg(tmp_path / "p1", "utf8_mode = true\n", profile), on)
    assert (on / "app" / layout.PYFLAGS_FILE).read_bytes() == b"-X utf8"
    assert f'{exe}" -X utf8 -B "%~dp0app' in (on / "launch.cmd").read_text(encoding="ascii")

    off = tmp_path / "off"
    layout.write_entry(_cfg(tmp_path / "p2", "", profile), off)
    assert not (off / "app" / layout.PYFLAGS_FILE).exists()
    assert f'{exe}" -B "%~dp0app' in (off / "launch.cmd").read_text(encoding="ascii")


@pytest.mark.parametrize("content, expect", [(b"-X utf8", ["-X", "utf8"]), (None, []),
                                             (b"-X utf8 -c evil", []), (b"-I", [])])
def test_supervisor_child_command_flags(tmp_path, content, expect):
    bundle = tmp_path / "b"
    layout.write_entry(_cfg(tmp_path / "p"), bundle)              # job 프로파일 → __baro_service__.py
    f = bundle / "app" / layout.PYFLAGS_FILE
    if content is None:
        f.unlink(missing_ok=True)
    else:
        f.write_bytes(content)
    code = ("import json, runpy, sys; g = runpy.run_path(sys.argv[1]); "
            "print(json.dumps(g['child_command']()))")
    p = subprocess.run([sys.executable, "-c", code, str(bundle / "app" / "__baro_service__.py")],
                       capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    cmd = json.loads(p.stdout)
    assert cmd[1:1 + len(expect)] == expect
    assert cmd[1 + len(expect):1 + len(expect) + 2] == ["-u", "-B"]
