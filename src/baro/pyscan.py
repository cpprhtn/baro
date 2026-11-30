"""번들 안 Python 쪽 검사: site-packages의 .pth 처리, 앱 코드가 쓰는 표준 모듈 중 런타임에 없는 것.

.pth: 번들 런타임은 ._pth에 'import site'를 넣지 않는다. 넣으면 격리 모드인데도 사용자 site
(%APPDATA%\\Python\\PythonXY\\site-packages)가 켜져 그 안의 .pth 코드까지 실행된다(E11에서 확인).
대신 .pth를 직접 처리한다.
  - 경로 줄 → 빌드 시 ._pth에 옮겨 적는다(모든 인터프리터 시작에 적용, 하위 프로세스 포함).
  - import 줄 → baro 진입점이 site.addsitedir(<번들 site-packages>)로 실행한다
    (메인 프로세스와 multiprocessing spawn 자식. 앱이 sys.executable로 직접 띄운 하위 프로세스는 제외).
"""
from __future__ import annotations

import ast
import csv
import json
import subprocess
from pathlib import Path

from .util import clean_env, decode


def scan_pth(site_packages: Path) -> dict:
    """site.addpackage와 같은 규칙으로 .pth를 읽는다. 번들 밖을 가리키는 경로는 거부."""
    sp = site_packages.resolve()
    paths: list[str] = []
    imports: list[dict] = []
    rejected: list[dict] = []
    files = sorted(p for p in site_packages.glob("*.pth") if p.is_file())
    for f in files:
        for raw in f.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(("import ", "import\t")):
                imports.append({"file": f.name, "line": line})
                continue
            target = (sp / line.rstrip()).resolve()
            try:
                rel = target.relative_to(sp)
            except ValueError:
                rejected.append({"file": f.name, "line": line, "reason": "번들 site-packages 밖"})
                continue
            if not target.is_dir():
                rejected.append({"file": f.name, "line": line, "reason": "폴더 없음"})
                continue
            r = rel.as_posix()
            if r not in (".", "") and r not in paths:
                paths.append(r)
    return {"files": [f.name for f in files], "paths": paths, "imports": imports, "rejected": rejected}


def project_files(site_packages: Path, project_wheel: str) -> list[Path]:
    """프로젝트 wheel이 설치한 .py 파일(RECORD 기준). 의존성 코드는 제외."""
    dist = "-".join(project_wheel.split("-")[:2])            # name-version
    rec = site_packages / f"{dist}.dist-info" / "RECORD"
    if not rec.exists():
        return []
    out = []
    with rec.open(encoding="utf-8", newline="") as fh:
        for row in csv.reader(fh):
            if row and row[0].endswith(".py") and ".dist-info/" not in row[0]:
                p = site_packages / row[0]
                if p.exists():
                    out.append(p)
    return out


def imported_top_modules(files: list[Path]) -> dict[str, list[str]]:
    """절대 import의 최상위 모듈 이름 → 그 이름을 쓰는 파일들."""
    found: dict[str, list[str]] = {}
    for f in files:
        try:
            tree = ast.parse(f.read_bytes(), filename=str(f))
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for n in names:
                top = n.split(".")[0]
                found.setdefault(top, [])
                if f.name not in found[top]:
                    found[top].append(f.name)
    return found


_PROBE = ("import importlib.util, json, sys; names = json.loads(sys.argv[1]); "
          "print(json.dumps([n for n in names if n in sys.stdlib_module_names and importlib.util.find_spec(n) is None]))")


def missing_stdlib(bundle: Path, modules: dict[str, list[str]]) -> dict[str, list[str]]:
    """앱 코드가 import하는 표준 모듈 중 번들 런타임(embeddable)에 없는 것. 예: tkinter, venv."""
    if not modules:
        return {}
    p = subprocess.run([str(bundle / "runtime" / "python.exe"), "-B", "-c", _PROBE, json.dumps(sorted(modules))],
                       capture_output=True, cwd=bundle, env=clean_env(), timeout=120)
    if p.returncode != 0:
        return {"(검사 실패)": [decode(p.stderr)[-300:]]}
    return {n: modules[n] for n in json.loads(decode(p.stdout))}


def addsitedir_code() -> str:
    """번들 python으로 -c 실행할 때 진입점과 같은 .pth 처리를 하는 코드 조각."""
    return ("import os as _o, site as _s, sys as _y; "
            "_s.addsitedir(_o.path.normpath(_o.path.join(_y.prefix, '..', 'site-packages'))); ")
