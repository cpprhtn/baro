"""VC++ 런타임 app-local 번들.

torch·TensorFlow처럼 msvcp140.dll을 자기 휠에 넣지 않는 패키지는 대상 PC의 VC++ 재배포(System32)에
기댄다(실측: torch가 msvcp140 등을 System32에서 로드). 그런 의존이 있으면 빌드 PC System32의 VC++ 세트를 번들 runtime\\에 넣는다.
runtime\\은 python.exe의 폴더라 DLL 검색에서 System32보다 먼저 찾는다.

규칙
- 하나씩 고르지 않고 핵심 세트를 통째로 넣는다. msvcp140_atomic_wait처럼 정적 import 없이
  동적으로 로드되는 DLL이 있어서다.
- 세트는 한 버전으로 맞춘다. msvcp는 같거나 새 vcruntime이 필요하므로, 빌드 PC 쪽이 더 새 버전이면
  runtime\\vcruntime140*.dll(python.org 제공)도 같은 버전으로 교체한다. 둘 다 Microsoft 서명이다.
- Microsoft 서명이 유효한 파일만 넣는다.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pefile

from . import authenticode
from .errors import BaroError
from .util import sha256_file

CORE = ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "msvcp140_atomic_wait.dll",
        "msvcp140_codecvt_ids.dll", "vcruntime140_threads.dll", "concrt140.dll")
VCRUNTIME = ("vcruntime140.dll", "vcruntime140_1.dll")
SIGNERS = {"Microsoft Corporation", "Microsoft Windows", "Microsoft Windows Software Compatibility Publisher"}


def file_version(path: Path) -> tuple[int, int, int, int]:
    pe = pefile.PE(str(path), fast_load=True)
    try:
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]])
        fi = pe.VS_FIXEDFILEINFO[0]
        return (fi.FileVersionMS >> 16, fi.FileVersionMS & 0xFFFF, fi.FileVersionLS >> 16, fi.FileVersionLS & 0xFFFF)
    finally:
        pe.close()


def _v(t) -> str:
    return ".".join(map(str, t))


def bundle_vc_runtime(bundle: Path, missing: dict, sys32: Path | None = None) -> dict:
    """missing: depscan의 vc_runtime_missing({dll: {...}}). 넣은 파일과 버전을 돌려준다."""
    rt = bundle / "runtime"
    sys32 = sys32 or Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    wanted = set(CORE) | {d for d in missing if not d.endswith("d.dll")}    # mfc140u.dll 등 개별 의존 포함
    absent_required = sorted(d for d in missing if not (sys32 / d).exists())
    if absent_required:
        raise BaroError("deps", f"번들에 넣을 VC++ 런타임이 빌드 PC에도 없습니다: {', '.join(absent_required)}",
                        hint="빌드 PC에 최신 Microsoft Visual C++ 재배포 가능 패키지(x64)를 설치하세요. "
                             '대상 PC 설치에 맡기려면 [tool.baro] vc_runtime = "system".')
    copy = sorted(d for d in wanted if (sys32 / d).exists())

    # 교체 여부는 vcruntime끼리 비교한다. 최종 vcruntime보다 새 msvcp는 아래에서 거부한다.
    rt_ver = file_version(rt / "vcruntime140.dll")
    sys_vcrt = file_version(sys32 / "vcruntime140.dll") if (sys32 / "vcruntime140.dll").exists() else None
    replace_vcruntime = bool(sys_vcrt and sys_vcrt > rt_ver)
    if replace_vcruntime:
        copy += [d for d in VCRUNTIME if (sys32 / d).exists()]

    sigs = authenticode.check([sys32 / d for d in copy])
    bad = {p.name: f"{s.status} {s.signer}".strip() for p, s in sigs.items() if not (s.valid and s.signer in SIGNERS)}
    if bad:
        raise BaroError("deps", "빌드 PC의 VC++ 런타임 서명이 Microsoft가 아닙니다.",
                        detail="\n".join(f"{k}: {v}" for k, v in bad.items()),
                        hint="VC++ 재배포 패키지를 다시 설치하세요. 의도한 것이면 vc_runtime = \"system\".")

    final_vcrt = sys_vcrt if replace_vcruntime else rt_ver
    out = []
    for d in copy:
        v = file_version(sys32 / d)
        if d.startswith("msvcp140") and v > final_vcrt:
            raise BaroError("deps", f"{d} {_v(v)}가 번들 vcruntime {_v(final_vcrt)}보다 새 버전입니다(버전이 섞이면 충돌 위험).",
                            hint="빌드 PC의 VC++ 재배포를 다시 설치해 세트 버전을 맞추세요.")
        shutil.copy2(sys32 / d, rt / d)
        out.append({"file": d, "version": _v(v), "sha256": sha256_file(rt / d), "signer": sigs[sys32 / d].signer})
    return {"copied": out, "replaced_vcruntime": replace_vcruntime,
            "vcruntime_before": _v(rt_ver), "vcruntime_after": _v(final_vcrt)}
