"""`baro build`: pyproject.toml + uv.lock → 폴더 번들 + 매니페스트(+서명) + 허용 목록 목록 + 리포트."""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from . import allowlist, depscan, install, layout, manifest, pyscan, runtime, signing, vcruntime
from .config import load_config
from .errors import BaroError
from .util import clean_env, decode, iter_files

import subprocess

APPLY_MAX_PATH = 259
ROOT_BUDGET_WARN = 100
_TK_MISSING = re.compile(r"No module named '_?tkinter'")


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {p.relative_to(root).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in iter_files(root)}


def _smoke(cfg, bundle: Path) -> dict:
    """진입 모듈을 import만 해 본다(창을 띄우거나 서비스를 시작하지 않음). 번들 자기 쓰기도 감지."""
    before = _snapshot(bundle)
    code = pyscan.addsitedir_code() + f"import importlib; importlib.import_module({cfg.entry_module!r})"
    if cfg.entry_func:
        code += f"; getattr(importlib.import_module({cfg.entry_module!r}), {cfg.entry_func!r})"
    p = subprocess.run([str(bundle / "runtime" / "python.exe"), *cfg.python_flags, "-B", "-c", code],
                       capture_output=True, cwd=bundle, env=clean_env(), timeout=300)
    after = _snapshot(bundle)
    writes = sorted(set(after) - set(before)) + sorted(k for k in before if k in after and before[k] != after[k])
    if p.returncode != 0:
        err = decode(p.stderr)[-2000:]
        hint = "진입 모듈 import가 실패했습니다."
        if "UnicodeDecodeError" in err and "cp949" in err.lower() and not cfg.utf8_mode:
            hint += (" 패키지가 인코딩을 지정하지 않고 파일을 읽어 한국어 Windows 기본 인코딩(cp949)으로 깨졌습니다. "
                     "[tool.baro] utf8_mode = true로 두면 번들 python이 항상 UTF-8 모드로 실행됩니다.")
        elif _TK_MISSING.search(err):
            hint += ' tkinter가 필요합니다. [tool.baro] tkinter = "auto"(기본) 또는 true로 두세요.'
        elif "DLL load failed" in err:
            hint += " 네이티브 DLL을 찾지 못했습니다. 리포트의 deps(번들 밖 의존 DLL)를 확인하세요."
        elif "ModuleNotFoundError" in err:
            hint += " pyproject.toml의 dependencies와 [tool.baro] entry를 확인하세요."
        raise BaroError("smoke", f"스모크 테스트 실패: import {cfg.entry_module}", hint=hint, detail=err)
    return {"ok": True, "self_writes": writes[:20], "self_write_count": len(writes)}


def _service_warnings(cfg) -> list[dict]:
    """감독기(콘솔 없음) 아래에서 문제가 되는 서버 실행 방식."""
    if cfg.profile != "service":
        return []
    out, args = [], list(cfg.args)
    if "--reload" in args:
        out.append({"kind": "service", "message": "서비스에서 --reload는 쓰지 마세요(파일 감시 자식 프로세스가 정상 종료되지 않음)."})
    for i, a in enumerate(args):
        n = a.split("=", 1)[1] if a.startswith("--workers=") else (args[i + 1] if a == "--workers" and i + 1 < len(args) else None)
        if n and n.isdigit() and int(n) > 1:
            out.append({"kind": "service", "message": f"--workers {n}: Windows에서 워커 종료는 콘솔 신호(CTRL_BREAK)가 필요해 서비스에서 실패합니다.",
                        "hint": "워커 1개로 두거나, PC에 여러 서비스를 다른 포트로 띄우세요."})
    if "runserver" in args or cfg.entry_module.endswith("runserver"):
        out.append({"kind": "service", "message": "Django runserver는 운영용이 아니고, 자동 리로더가 프로세스를 이중으로 띄웁니다.",
                    "hint": "waitress로 띄우세요. 예: 앱에 serve() 함수를 두고 waitress.serve(application, host=\"0.0.0.0\", port=8000) 호출, entry = \"mysite.serve:serve\""})
    return out


def build(project_dir: Path, *, out_dir: Path | None = None, python_zip: Path | None = None,
          python_full_zip: Path | None = None,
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
    # 서명은 PE 파일만 확인된다. 표준 라이브러리 zip·.py까지 포함한 zip 전체를 python.org 공개 해시와 대조
    origin = [runtime.verify_official(zip_path, runtime.EMBED_URL.format(v=cfg.python), cfg.python)]
    rt = runtime.install_runtime(zip_path, bundle / "runtime", cfg.python_tag, allow_unsigned=allow_unsigned_runtime)
    step("런타임 준비·서명 검증")

    inst = install.install(cfg, bundle / "site-packages", bundle / "runtime" / "python.exe")
    step("의존성·프로젝트 설치")

    pruned = layout.prune(cfg, bundle / "site-packages")
    pth = pyscan.scan_pth(bundle / "site-packages")
    runtime.write_pth(bundle / "runtime", cfg.python_tag, pth["paths"])
    # setuptools의 distutils-precedence.pth는 하위 프로세스에서 빠져도 영향이 없다 → 경고에서 제외
    pth_imports = [i for i in pth["imports"] if "_distutils_hack" not in i["line"]]
    if pth_imports:
        warnings.append({"kind": "pth", "message": f".pth의 import 줄 {len(pth_imports)}개는 baro 진입점과 multiprocessing 자식에서만 실행됩니다. "
                                                   "앱이 sys.executable로 직접 띄우는 하위 프로세스에서는 실행되지 않습니다.",
                         "detail": "\n".join(f"{i['file']}: {i['line']}" for i in pth_imports),
                         "hint": "pywin32라면 하위 프로세스 코드에서 win32api 등보다 pywintypes를 먼저 import하세요."})
    if pth["rejected"]:
        warnings.append({"kind": "pth", "message": f".pth 경로 줄 {len(pth['rejected'])}개를 무시했습니다(번들 밖이거나 없는 폴더).",
                         "detail": "\n".join(f"{r['file']}: {r['line']} ({r['reason']})" for r in pth["rejected"])})
    warnings += _service_warnings(cfg)
    layout.write_entry(cfg, bundle)
    imports = pyscan.imported_top_modules(pyscan.project_files(bundle / "site-packages", inst["project_wheel"]))
    tk: dict | None = None

    def add_tk(reason: str) -> dict:
        full = runtime.fetch_full(cfg.python, python_full_zip)
        origin.append(runtime.verify_official(full, runtime.FULL_URL.format(v=cfg.python), cfg.python))
        info = runtime.add_tkinter(full, bundle / "runtime", allow_unsigned=allow_unsigned_runtime)
        info["reason"] = reason
        layout.compile_bytecode(bundle, [bundle / "runtime" / "tkinter"])
        log(f"  tkinter 추가({reason}): {info['tcl_version']}, 파일 {info['files']}개, {info['size_mb']}MB")
        return info

    if cfg.tkinter is True:
        tk = add_tk("tkinter = true")
    elif cfg.tkinter == "auto" and "tkinter" in imports:
        tk = add_tk("앱 코드가 import")
    comp = layout.compile_bytecode(bundle)
    if not comp["ok"]:
        warnings.append({"kind": "compile", "message": "일부 파일을 바이트코드로 컴파일하지 못했습니다(해당 .py는 실행 시 컴파일되지 않고 소스로 실행).",
                         "detail": comp.get("detail")})
    step("정리·진입점·컴파일")

    deps = depscan.scan(bundle)
    vc = None
    if deps["vc_runtime_missing"] and cfg.vc_runtime == "bundle":
        vc = vcruntime.bundle_vc_runtime(bundle, deps["vc_runtime_missing"])
        log(f"  VC++ 런타임 app-local: {len(vc['copied'])}개 "
            + (f"(vcruntime {vc['vcruntime_before']} → {vc['vcruntime_after']} 교체)" if vc["replaced_vcruntime"] else ""))
        deps = depscan.scan(bundle)
    if deps["vc_runtime_missing"]:
        w = {"kind": "deps", "message": f"VC++ 런타임 {len(deps['vc_runtime_missing'])}종이 번들에 없습니다. "
                                        "아래 파일을 쓰는 기능은 VC++ 재배포가 없는 PC에서 실패합니다.",
             "detail": "\n".join(f"{dll} ← {', '.join(v['sample'])}" + (f" 외 {v['importers'] - len(v['sample'])}개" if v["importers"] > len(v["sample"]) else "")
                                 for dll, v in deps["vc_runtime_missing"].items())}
        if strict_deps:
            raise BaroError("deps", w["message"], hint="해당 DLL을 번들에 포함하거나 preflight 전제조건으로 문서화하세요.", detail=w["detail"])
        warnings.append(w)
    if deps["driver_or_thirdparty"]:
        warnings.append({"kind": "deps", "message": "드라이버·제3자 DLL에 의존합니다(대상 PC 전제조건).",
                         "detail": ", ".join(deps["driver_or_thirdparty"])})
    step("번들 밖 DLL 검사")

    try:
        smoke = _smoke(cfg, bundle)
    except BaroError as e:
        # 의존성(customtkinter 등)이 진입 모듈 import 중에 tkinter를 쓰는 경우
        if not (cfg.tkinter == "auto" and tk is None and _TK_MISSING.search(e.detail or "")):
            raise
        tk = add_tk("진입 모듈 import 중 필요")
        deps = depscan.scan(bundle)
        smoke = _smoke(cfg, bundle)
    if smoke["self_write_count"]:
        warnings.append({"kind": "self_write", "message": f"스모크 테스트 중 번들에 {smoke['self_write_count']}개 파일이 쓰였습니다(번들 불변 위반).",
                         "detail": "\n".join(smoke["self_writes"])})
    gaps = pyscan.missing_stdlib(bundle, imports)
    if gaps:
        warnings.append({"kind": "stdlib_missing",
                         "message": f"앱 코드가 번들 런타임(python.org embeddable)에 없는 표준 모듈을 import합니다: {', '.join(gaps)}",
                         "detail": "\n".join(f"{m} ← {', '.join(fs)}" for m, fs in gaps.items()),
                         "hint": "embeddable에는 venv·ensurepip·idlelib가 없습니다."
                                 + (" tkinter는 [tool.baro] tkinter = \"auto\"(기본) 또는 true면 넣습니다." if "tkinter" in gaps else "")})
    step("스모크 테스트(import)")

    unverified = [o for o in origin if o["status"] != "ok"]
    if unverified:
        warnings.append({"kind": "runtime_hash", "message": "python.org 공개 해시와 대조하지 못했습니다(오프라인이거나 목록에 없음).",
                         "detail": "\n".join(f"{o['file']}: sha256 {o['sha256']}" for o in unverified),
                         "hint": "네트워크가 되는 PC에서 같은 파일의 해시를 python.org와 비교해 두세요."})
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

    # 장비 apply는 <root>\releases\<ver>\<상대 경로>가 259자 이하여야 설치한다(MAX_PATH)
    longest = max(m["files"], key=len)
    root_budget = APPLY_MAX_PATH - len(longest) - len(f"\\releases\\{cfg.version}\\")
    if root_budget < ROOT_BUDGET_WARN:
        top = longest.split("/")[1] if longest.startswith("site-packages/") else longest.split("/")[0]
        warnings.append({"kind": "path_length",
                         "message": f"가장 긴 파일 경로가 {len(longest)}자라 장비의 앱 루트 경로는 {root_budget}자 이하여야 합니다.",
                         "detail": longest,
                         "hint": f'실행에 필요 없는 깊은 폴더(C 헤더 등)는 [tool.baro] exclude로 빼세요. 예: exclude = ["{top}/include/*"]'})

    size = sum(p.stat().st_size for p in iter_files(bundle))
    report = {
        "ok": True, "app_id": cfg.app_id, "version": cfg.version, "profile": cfg.profile,
        "bundle": str(bundle), "sidecar": str(side), "signed": signed,
        "files": len(m["files"]), "size_mb": round(size / 2**20, 1),
        "runtime": {k: rt[k] for k in ("pe_files", "signed_valid", "signers", "zip_sha256")},
        "install": inst, "pruned": pruned, "pth": pth, "stdlib_missing": gaps, "compile_ok": comp["ok"], "deps": deps,
        "vc_runtime": vc, "tkinter": tk, "runtime_origin": origin, "longest_path": len(longest), "apply_root_max_len": root_budget,
        "smoke": smoke, "allowlist": allow, "warnings": warnings, "steps_sec": steps,
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }
    (side / "build-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report
