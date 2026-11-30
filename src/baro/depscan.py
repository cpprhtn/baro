"""번들 밖에서 와야 하는 DLL 검사.

번들의 모든 PE가 import하는 DLL을 분류한다.
  bundled              번들 안에 같은 이름이 있음
  os_apiset            api-ms-win-*/ext-ms-* (OS API set)
  os                   빌드 PC System32에 있고 'Microsoft Windows' 서명 → 대상 PC에도 있다고 본다
  vc_runtime_missing   VC++ 런타임인데 번들에 없음 → 대상 PC에 VC++ 재배포가 필요
  driver_or_thirdparty System32에 있지만 Microsoft Windows 서명이 아님(예: nvcuda.dll) → 드라이버 전제조건
  unresolved           어디에도 없음(선택 플러그인일 수 있음)
"""
from __future__ import annotations

import os
from collections import defaultdict
from pathlib import Path

import pefile

from . import authenticode
from .util import is_pe

VC_RUNTIME_PREFIXES = ("vcruntime140", "msvcp140", "concrt140", "vcomp140", "vccorlib140", "mfc140")
OS_SIGNERS = {"Microsoft Windows", "Microsoft Windows Publisher"}


def _imports(path: Path) -> set[str]:
    try:
        pe = pefile.PE(str(path), fast_load=True)
        pe.parse_data_directories(directories=[
            pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"],
            pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT"]])
        names = set()
        for attr in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT"):
            for e in getattr(pe, attr, []):
                names.add(e.dll.decode("ascii", "replace").lower())
        pe.close()
        return names
    except pefile.PEFormatError:
        return set()


def scan(bundle: Path) -> dict:
    pes = [p for p in bundle.rglob("*") if p.is_file() and is_pe(p)]
    provided = {p.name.lower() for p in pes}
    importers: dict[str, list[str]] = defaultdict(list)
    for p in pes:
        for d in _imports(p):
            importers[d].append(p.relative_to(bundle).as_posix())

    sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    classes: dict[str, str] = {}
    to_check: list[Path] = []
    for d in importers:
        if d in provided:
            classes[d] = "bundled"
        elif d.startswith(("api-ms-win-", "ext-ms-")):
            classes[d] = "os_apiset"
        elif d.startswith(VC_RUNTIME_PREFIXES):
            classes[d] = "vc_runtime_missing"
        elif (sys32 / d).exists():
            to_check.append(sys32 / d)
        else:
            classes[d] = "unresolved"
    for path, sig in authenticode.check(to_check).items():
        classes[path.name.lower()] = "os" if (sig.valid and sig.signer in OS_SIGNERS) else "driver_or_thirdparty"

    def group(c):
        return {d: {"importers": len(importers[d]), "sample": sorted(importers[d])[:3]}
                for d in sorted(importers) if classes[d] == c}

    counts: dict[str, int] = defaultdict(int)
    for c in classes.values():
        counts[c] += 1
    return {"pe_files": len(pes), "counts": dict(counts),
            "vc_runtime_missing": group("vc_runtime_missing"),
            "driver_or_thirdparty": group("driver_or_thirdparty"),
            "unresolved": group("unresolved")}
