"""GUI 툴킷 지원: tkinter 추가, Qt 5 한글 경로 우회, 플랫폼 휠 없음 오류 해석."""
import os
import subprocess
import sys
import zipfile
from importlib import resources

import pytest

from baro import runtime
from baro.config import load_config
from baro.errors import BaroError
from baro.install import no_wheel_packages

BOOT = resources.files("baro").joinpath("assets/__baro_boot__.py").read_text(encoding="utf-8")
FAKE_PE = b"MZ" + b"\0" * 62


def _full_zip(path, tcl9=False):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("python.exe", FAKE_PE)
        z.writestr("DLLs/_tkinter.pyd", FAKE_PE)
        z.writestr("DLLs/_ssl.pyd", FAKE_PE)                       # tkinter와 무관 → 복사 안 함
        z.writestr("DLLs/zlib1.dll", FAKE_PE)
        if tcl9:
            z.writestr("DLLs/tcl90.dll", FAKE_PE)
            z.writestr("DLLs/tcl9tk90.dll", FAKE_PE)
        else:
            z.writestr("DLLs/tcl86t.dll", FAKE_PE)
            z.writestr("DLLs/tk86t.dll", FAKE_PE)
            z.writestr("tcl/tcl8.6/init.tcl", "# init")
            z.writestr("tcl/tk8.6/ttk/ttk.tcl", "# ttk")
            z.writestr("tcl/tk8.6/demos/widget", "# demo")             # 데모·빌드 도구·링크 파일은 뺀다
            z.writestr("tcl/nmake/x86_64-w64-mingw32-nmakehlp.exe", FAKE_PE)
            z.writestr("tcl/tcl86t.lib", "lib")
            z.writestr("tcl/tclConfig.sh", "sh")
            z.writestr("tcl/tix8.4.3/tix84.dll", FAKE_PE)
        z.writestr("Lib/tkinter/__init__.py", "")
        z.writestr("Lib/tkinter/ttk.py", "")
        z.writestr("Lib/idlelib/idle.py", "")                          # 복사 안 함
    return path


@pytest.mark.parametrize("tcl9", [False, True])
def test_add_tkinter_copies_only_tk_parts(tmp_path, tcl9):
    rt = tmp_path / "runtime"
    rt.mkdir()
    (rt / "zlib1.dll").write_bytes(b"embeddable")                      # 이미 있으면 덮지 않는다
    info = runtime.add_tkinter(_full_zip(tmp_path / "full.zip", tcl9), rt, allow_unsigned=True)
    got = sorted(p.relative_to(rt).as_posix() for p in rt.rglob("*") if p.is_file())
    dlls = ["tcl90.dll", "tcl9tk90.dll"] if tcl9 else ["tcl86t.dll", "tk86t.dll"]
    tcl = [] if tcl9 else ["tcl/tcl8.6/init.tcl", "tcl/tk8.6/ttk/ttk.tcl"]
    assert got == sorted(["_tkinter.pyd", "zlib1.dll", *dlls, *tcl, "tkinter/__init__.py", "tkinter/ttk.py"])
    assert (rt / "zlib1.dll").read_bytes() == b"embeddable"
    assert info["tcl_version"] == ("tcl90" if tcl9 else "tcl86t")


def test_add_tkinter_rejects_unsigned(tmp_path):
    rt = tmp_path / "runtime"
    rt.mkdir()
    with pytest.raises(BaroError, match="서명"):
        runtime.add_tkinter(_full_zip(tmp_path / "full.zip"), rt)


def test_add_tkinter_requires_tkinter_in_zip(tmp_path):
    z = tmp_path / "x.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("python.exe", FAKE_PE)
    with pytest.raises(BaroError, match="tkinter가 없"):
        runtime.add_tkinter(z, tmp_path, allow_unsigned=True)


def _project(tmp_path, extra=""):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "a"\nversion = "1.0"\n[tool.baro]\npython = "3.14.10"\nentry = "a.m:main"\n'
        'profile = "gui"\n' + extra, encoding="utf-8")
    return tmp_path


def test_config_tkinter_option(tmp_path):
    assert load_config(_project(tmp_path)).tkinter == "auto"
    assert load_config(_project(tmp_path, "tkinter = true\n")).tkinter is True
    assert load_config(_project(tmp_path, "tkinter = false\n")).tkinter is False
    with pytest.raises(BaroError, match="tkinter"):
        load_config(_project(tmp_path, 'tkinter = "yes"\n'))


def test_no_wheel_packages_parses_uv_errors():
    out = ("Using CPython 3.14.10\n"
           "error: Package `pyqt5-qt5` can't be installed because it is marked as `--no-build` but has no binary distribution\n")
    assert no_wheel_packages(out) == ["pyqt5-qt5"]
    out2 = "error: Distribution `foo==1.0 @ registry+https://pypi.org/simple` can't be installed because it doesn't have a source distribution or wheel for the current platform"
    assert no_wheel_packages(out2) == ["foo==1.0 @ registry+https://pypi.org/simple"]
    assert no_wheel_packages("error: hash mismatch") == []


def _boot_env(bundle, env_extra=None):
    app = bundle / "app"
    app.mkdir(parents=True)
    (app / "__baro_boot__.py").write_text(BOOT.replace("{app_id}", "demo"), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "QT_PLUGIN_PATH"} | (env_extra or {})
    code = "import sys; sys.path.insert(0, sys.argv[1]); import __baro_boot__, os; print(os.environ.get('QT_PLUGIN_PATH', ''))"
    p = subprocess.run([sys.executable, "-c", code, str(app)], capture_output=True, env=env, timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    return p.stdout.decode("utf-8").strip()


@pytest.mark.parametrize("name, expect", [("한글 번들", True), ("ascii-bundle", False)])
def test_boot_sets_qt5_plugin_path_only_for_non_ascii(tmp_path, name, expect):
    bundle = tmp_path / name
    plugins = bundle / "site-packages" / "PyQt5" / "Qt5" / "plugins"
    plugins.mkdir(parents=True)
    got = _boot_env(bundle)
    assert got == (str(plugins) if expect and str(bundle).isascii() is False else "")


def test_boot_keeps_existing_qt_plugin_path(tmp_path):
    bundle = tmp_path / "한글"
    (bundle / "site-packages" / "PyQt5" / "Qt5" / "plugins").mkdir(parents=True)
    assert _boot_env(bundle, {"QT_PLUGIN_PATH": r"C:\custom"}) == r"C:\custom"
