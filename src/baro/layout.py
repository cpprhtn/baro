"""번들 정리·진입점 생성·바이트코드 컴파일.

- site-packages/bin의 entry-point exe는 빌드 시점 python 경로를 박아 옮기면 깨진다 → 제거.
- timestamp .pyc는 반입 중 mtime이 바뀌면 번들에 다시 쓰인다 → unchecked-hash로 컴파일.
  컴파일 시 빌드 경로를 지운다(co_filename에 절대 경로가 남지 않게).
"""
from __future__ import annotations

import fnmatch
import shutil
from importlib import resources
from pathlib import Path

from .config import BaroConfig
from .util import clean_env, run

_MAIN_TMPL = """\"\"\"baro가 생성한 진입점. 직접 수정하지 마세요(다음 빌드에서 덮어씀).\"\"\"
import __baro_boot__  # noqa: F401  공통 부트스트랩(데이터 경로, .pth, stdout)
import sys

ARGS = {args}   # [tool.baro] args: 실행 인자 앞에 붙는다
{entry_code}"""

_LAUNCH_CMD = {
    "console": '@echo off\r\n"%~dp0runtime\\python.exe" {flags}-B "%~dp0app\\__baro_main__.py" %*\r\nexit /b %ERRORLEVEL%\r\n',
    "gui": '@echo off\r\nstart "" "%~dp0runtime\\pythonw.exe" {flags}-B "%~dp0app\\__baro_main__.py" %*\r\n',
}
# 번들 python 실행 옵션(예: -X utf8). 장비 run.cmd·감독기·헬스체크·pre_start가 실행할 때 읽는다.
PYFLAGS_FILE = "__baro_pyflags__.txt"


def prune(cfg: BaroConfig, site_packages: Path) -> dict:
    removed = {"bin": 0, "tests_dirs": 0, "pycache_dirs": 0, "excluded": 0}
    b = site_packages / "bin"
    if b.exists():
        removed["bin"] = sum(1 for _ in b.rglob("*") if _.is_file())
        shutil.rmtree(b)
    for d in sorted(site_packages.rglob("__pycache__"), key=lambda p: len(p.parts), reverse=True):
        if d.is_dir():
            shutil.rmtree(d)
            removed["pycache_dirs"] += 1
    if cfg.prune_tests:
        for d in sorted(site_packages.rglob("tests"), key=lambda p: len(p.parts), reverse=True):
            # 최상위 'tests' 패키지(배포판 이름이 tests인 경우)는 건드리지 않는다
            if d.is_dir() and d.parent != site_packages:
                shutil.rmtree(d)
                removed["tests_dirs"] += 1
    for pat in cfg.exclude:
        for p in list(site_packages.rglob("*")):
            rel = p.relative_to(site_packages).as_posix()
            if p.exists() and fnmatch.fnmatch(rel, pat):
                shutil.rmtree(p) if p.is_dir() else p.unlink()
                removed["excluded"] += 1
    return removed


def _asset(name: str) -> str:
    return resources.files("baro").joinpath(f"assets/{name}").read_text(encoding="utf-8")


def write_entry(cfg: BaroConfig, bundle: Path) -> None:
    app = bundle / "app"
    app.mkdir(parents=True, exist_ok=True)
    (app / "__baro_boot__.py").write_text(_asset("__baro_boot__.py").replace("{app_id}", cfg.app_id), encoding="utf-8")
    if cfg.entry_func:
        code = (f"from {cfg.entry_module} import {cfg.entry_func} as _entry\n\n"
                "if __name__ == \"__main__\":\n    sys.argv[1:1] = ARGS\n    sys.exit(_entry())\n")
    else:
        code = ("import runpy\n\nif __name__ == \"__main__\":\n    sys.argv[1:1] = ARGS\n"
                f"    runpy.run_module(\"{cfg.entry_module}\", run_name=\"__main__\", alter_sys=True)\n")
    (app / "__baro_main__.py").write_text(
        _MAIN_TMPL.replace("{args}", repr(list(cfg.args))).replace("{entry_code}", code), encoding="utf-8")
    cmd = _asset("__baro_cmd__.py").replace("COMMANDS: dict = {}", f"COMMANDS: dict = {dict(cfg.commands)!r}", 1)
    (app / "__baro_cmd__.py").write_text(cmd, encoding="utf-8")
    if cfg.profile in ("service", "job"):   # 서비스·예약 작업 감독기(stdlib + ctypes)
        (app / "__baro_service__.py").write_text(_asset("baro_service.py"), encoding="utf-8")
    flags = cfg.python_flags
    if flags:
        (app / PYFLAGS_FILE).write_bytes(" ".join(flags).encode("ascii"))   # 줄바꿈 없음(cmd set /p로 읽음)
    kind = "gui" if cfg.profile == "gui" else "console"
    launch = _LAUNCH_CMD[kind].replace("{flags}", "".join(f + " " for f in flags))
    (bundle / "launch.cmd").write_bytes(launch.encode("ascii"))


def compile_bytecode(bundle: Path, dirs: list[Path] | None = None) -> dict:
    py = bundle / "runtime" / "python.exe"
    dirs = dirs or [bundle / "site-packages", bundle / "app"]
    try:
        run([py, "-m", "compileall", "-q", "-f", "--invalidation-mode", "unchecked-hash",
             "-s", bundle, "-p", "<bundle>", *dirs],
            kind="install", what="바이트코드 컴파일", env=clean_env(), cwd=bundle)
        return {"ok": True}
    except Exception as e:  # 일부 패키지의 템플릿·py2 파일은 컴파일 실패가 정상일 수 있다
        detail = getattr(e, "detail", "") or str(e)
        return {"ok": False, "detail": detail[-1500:]}
