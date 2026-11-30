"""`baro build`: pyproject.toml + uv.lock → 폴더 번들 + 매니페스트(+서명) + 허용 목록 목록 + 리포트."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from . import allowlist, depscan, install, layout, manifest, runtime, signing
from .config import load_config
from .errors import BaroError
from .util import clean_env, decode, iter_files

import subprocess


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in iter_files(root)}


def _smoke(cfg, bundle: Path) -> dict:
    """진입 모듈을 import만 해 본다(창을 띄우거나 서비스를 시작하지 않음). 번들 자기 쓰기도 감지."""
    before = _snapshot(bundle)
    code = f"import importlib; importlib.import_module({cfg.entry_module!r})"
    if cfg.entry_func:
        code += f"; getattr(importlib.import_module({cfg.entry_module!r}), {cfg.entry_func!r})"
    p = subprocess.run([str(bundle / "runtime" / "python.exe"), "-B", "-c", code],
                       capture_output=True, cwd=bundle, env=clean_env(), timeout=300)
    after = _snapshot(bundle)
    writes = sorted(set(after) - set(before)) + sorted(k for k in before if k in after and before[k] != after[k])
    if p.returncode != 0:
        err = decode(p.stderr)[-2000:]
        hint = "진입 모듈 import가 실패했습니다."
        if "DLL load failed" in err:
            hint += " 네이티브 DLL을 찾지 못했습니다. 리포트의 deps(번들 밖 의존 DLL)를 확인하세요."
        elif "ModuleNotFoundError" in err:
            hint += " pyproject.toml의 dependencies와 [tool.baro] entry를 확인하세요."
        raise BaroError("smoke", f"스모크 테스트 실패: import {cfg.entry_module}", hint=hint, detail=err)
    return {"ok": True, "self_writes": writes[:20], "self_write_count": len(writes)}


def build(project_dir: Path, *, out_dir: Path | None = None, python_zip: Path | None = None,
          sign_key: Path | None = None, allow_unsigned_runtime: bool = False,
          strict_deps: bool = False, skip_allowlist: bool = False, log=print) -> dict:
    t0 = time.perf_counter()
    steps: dict[str, float] = {}
    warnings: list[dict] = []

    def step(name):
        steps[name] = round(time.perf_counter() - t0, 2)
        log(f"  [{steps[name]:6.1f}s] {name}")

    cfg = load_config(project_dir)
    out_root = (out_dir or cfg.project_dir / "dist" / "baro").resolve()
    bundle = out_root / f"{cfg.app_id}-{cfg.version}"
    side = out_root / f"{cfg.app_id}-{cfg.version}.baro"   # 번들 밖 부속물(리포트·허용 목록)
    log(f"baro build: {cfg.app_id} {cfg.version} (python {cfg.python}, profile {cfg.profile})")
    log(f"  출력: {bundle}")

    lock_sha = install.check_lock(cfg)
    step("uv.lock 확인")
    for d in (bundle, side):
        if d.exists():
            shutil.rmtree(d)
    bundle.mkdir(parents=True)
    side.mkdir(parents=True)

    zip_path = runtime.fetch_embed(cfg.python, python_zip)
    rt = runtime.install_runtime(zip_path, bundle / "runtime", cfg.python_tag, allow_unsigned=allow_unsigned_runtime)
    step("런타임 준비·서명 검증")

    inst = install.install(cfg, bundle / "site-packages", bundle / "runtime" / "python.exe")
    step("의존성·프로젝트 설치")

    pruned = layout.prune(cfg, bundle / "site-packages")
    layout.write_entry(cfg, bundle)
    comp = layout.compile_bytecode(bundle)
    if not comp["ok"]:
        warnings.append({"kind": "compile", "message": "일부 파일을 바이트코드로 컴파일하지 못했습니다(해당 .py는 실행 시 컴파일되지 않고 소스로 실행).",
                         "detail": comp.get("detail")})
    step("정리·진입점·컴파일")

    deps = depscan.scan(bundle)
    if deps["vc_runtime_missing"]:
        w = {"kind": "deps", "message": f"VC++ 런타임 {len(deps['vc_runtime_missing'])}종이 번들에 없습니다. 대상 PC에 VC++ 재배포가 필요합니다.",
             "detail": ", ".join(deps["vc_runtime_missing"])}
        if strict_deps:
            raise BaroError("deps", w["message"], hint="해당 DLL을 번들에 포함하거나 preflight 전제조건으로 문서화하세요.", detail=w["detail"])
        warnings.append(w)
    if deps["driver_or_thirdparty"]:
        warnings.append({"kind": "deps", "message": "드라이버·제3자 DLL에 의존합니다(대상 PC 전제조건).",
                         "detail": ", ".join(deps["driver_or_thirdparty"])})
    step("번들 밖 DLL 검사")

    smoke = _smoke(cfg, bundle)
    if smoke["self_write_count"]:
        warnings.append({"kind": "self_write", "message": f"스모크 테스트 중 번들에 {smoke['self_write_count']}개 파일이 쓰였습니다(번들 불변 위반).",
                         "detail": "\n".join(smoke["self_writes"])})
    step("스모크 테스트(import)")

    m = manifest.build_manifest(cfg, bundle, runtime_info=rt, uv_lock_sha256=lock_sha)
    mbytes = manifest.write_manifest(bundle, m)
    signed = False
    if sign_key:
        (bundle / "manifest.sig").write_text(signing.sign(mbytes, sign_key), encoding="ascii")
        signed = True
    else:
        warnings.append({"kind": "unsigned", "message": "서명하지 않은 개발용 빌드입니다.",
                         "hint": "배포용은 `baro keygen`으로 만든 키로 --sign-key를 주세요."})
    step("매니페스트" + ("·서명" if signed else ""))

    allow = None
    if not skip_allowlist:
        allow = allowlist.export(bundle, side / "allowlist")
        step("허용 목록 목록")

    size = sum(p.stat().st_size for p in iter_files(bundle))
    report = {
        "ok": True, "app_id": cfg.app_id, "version": cfg.version, "profile": cfg.profile,
        "bundle": str(bundle), "sidecar": str(side), "signed": signed,
        "files": len(m["files"]), "size_mb": round(size / 2**20, 1),
        "runtime": {k: rt[k] for k in ("pe_files", "signed_valid", "signers", "zip_sha256")},
        "install": inst, "pruned": pruned, "compile_ok": comp["ok"], "deps": deps,
        "smoke": smoke, "allowlist": allow, "warnings": warnings, "steps_sec": steps,
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }
    (side / "build-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report
