"""번들 정리·진입점 생성·바이트코드 컴파일.

- site-packages/bin의 entry-point exe는 빌드 시점 python 경로를 박아 옮기면 깨진다 → 제거.
- timestamp .pyc는 반입 중 mtime이 바뀌면 번들에 다시 쓰인다 → unchecked-hash로 컴파일.
  컴파일 시 빌드 경로를 지운다(co_filename에 절대 경로가 남지 않게).
"""
from __future__ import annotations

import fnmatch
import shutil
from pathlib import Path

from .config import BaroConfig
from .util import clean_env, run

_MAIN_TMPL = '''"""baro가 생성한 진입점. 직접 수정하지 마세요(다음 빌드에서 덮어씀)."""
import os
import sys
from pathlib import Path

BUNDLE = Path(__file__).resolve().parent.parent


def _data_dir() -> Path:
    env = os.environ.get("BARO_DATA")
    if env:
        return Path(env)
    if BUNDLE.parent.name.lower() == "releases":        # app-root/releases/<ver>/ 구조
        return BUNDLE.parent.parent / "data"
    return BUNDLE.parent / "{app_id}-data"


DATA = _data_dir()
# 번들은 불변: 라이브러리 캐시는 번들 밖 data/cache로 돌린다.
for _key, _sub in (("MPLCONFIGDIR", "matplotlib"), ("TORCH_HOME", "torch"),
                   ("HF_HOME", "huggingface"), ("XDG_CACHE_HOME", "xdg")):
    os.environ.setdefault(_key, str(DATA / "cache" / _sub))
os.environ.setdefault("BARO_BUNDLE", str(BUNDLE))
os.environ.setdefault("BARO_DATA_DIR", str(DATA))
sys.dont_write_bytecode = True
# 번들 site-packages의 .pth(import 줄 포함)를 표준 방식으로 처리. 사용자 site는 처리하지 않는다.
import site  # noqa: E402
site.addsitedir(str(BUNDLE / "site-packages"))

{entry_code}
'''

_LAUNCH_CMD = {
    "console": '@echo off\r\n"%~dp0runtime\\python.exe" -B "%~dp0app\\__baro_main__.py" %*\r\nexit /b %ERRORLEVEL%\r\n',
    "gui": '@echo off\r\nstart "" "%~dp0runtime\\pythonw.exe" -B "%~dp0app\\__baro_main__.py" %*\r\n',
}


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


def write_entry(cfg: BaroConfig, bundle: Path) -> None:
    app = bundle / "app"
    app.mkdir(parents=True, exist_ok=True)
    if cfg.entry_func:
        code = (f"from {cfg.entry_module} import {cfg.entry_func} as _entry\n\n"
                f"if __name__ == \"__main__\":\n    sys.exit(_entry())\n")
    else:
        code = ("import runpy\n\nif __name__ == \"__main__\":\n"
                f"    runpy.run_module(\"{cfg.entry_module}\", run_name=\"__main__\", alter_sys=True)\n")
    (app / "__baro_main__.py").write_text(
        _MAIN_TMPL.replace("{app_id}", cfg.app_id).replace("{entry_code}", code), encoding="utf-8")
    kind = "gui" if cfg.profile == "gui" else "console"
    (bundle / "launch.cmd").write_bytes(_LAUNCH_CMD[kind].encode("ascii"))


def compile_bytecode(bundle: Path) -> dict:
    py = bundle / "runtime" / "python.exe"
    try:
        run([py, "-m", "compileall", "-q", "-f", "--invalidation-mode", "unchecked-hash",
             "-s", bundle, "-p", "<bundle>", bundle / "site-packages", bundle / "app"],
            kind="install", what="바이트코드 컴파일", env=clean_env(), cwd=bundle)
        return {"ok": True}
    except Exception as e:  # 일부 패키지의 템플릿·py2 파일은 컴파일 실패가 정상일 수 있다
        detail = getattr(e, "detail", "") or str(e)
        return {"ok": False, "detail": detail[-1500:]}
