"""매니페스트 생성과 검증.

manifest.json의 files는 번들 안 모든 파일(manifest.json·manifest.sig 제외)의 sha256·크기다.
장비 쪽 apply 스크립트(PowerShell)가 같은 manifest.json + manifest.sig 형식을 읽는다.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import __version__
from .config import BaroConfig
from .util import iter_files, sha256_file

SCHEMA_VERSION = 1
EXCLUDED = {"manifest.json", "manifest.sig"}


def collect_files(bundle: Path) -> dict[str, dict]:
    out = {}
    for p in iter_files(bundle):
        rel = p.relative_to(bundle).as_posix()
        if rel in EXCLUDED:
            continue
        out[rel] = {"sha256": sha256_file(p), "size": p.stat().st_size}
    return out


def build_manifest(cfg: BaroConfig, bundle: Path, *, runtime_info: dict, uv_lock_sha256: str) -> dict:
    files = collect_files(bundle)
    return {
        "schema_version": SCHEMA_VERSION,
        "app_id": cfg.app_id,
        "version": cfg.version,
        "profile": cfg.profile,
        "entrypoint": {"entry": cfg.entry, "launcher": "launch.cmd"},
        "health": cfg.health_spec,
        "data_schema": cfg.data_schema,
        "args": list(cfg.args),
        "python_flags": cfg.python_flags,        # 기록용. 장비는 서명된 app\__baro_pyflags__.txt를 읽는다
        "commands": dict(cfg.commands),          # run.cmd <이름> → module:func
        "service": cfg.service_spec,             # 서비스·예약 작업 감독기와 장비 쪽 apply가 읽는다
        "python": {"version": cfg.python, "source": "python.org embeddable",
                   "zip_sha256": runtime_info["zip_sha256"]},
        "build": {"baro_version": __version__, "uv_lock_sha256": uv_lock_sha256,
                  "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
        # apply 스크립트와 호환: files는 {경로: sha256}
        "files": {k: v["sha256"] for k, v in files.items()},
        "sizes": {k: v["size"] for k, v in files.items()},
    }


def manifest_bytes(m: dict) -> bytes:
    return (json.dumps(m, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def write_manifest(bundle: Path, m: dict) -> bytes:
    data = manifest_bytes(m)
    (bundle / "manifest.json").write_bytes(data)
    return data


def verify_bundle(bundle: Path) -> dict:
    m = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    expected: dict[str, str] = m["files"]
    actual = collect_files(bundle)
    missing = sorted(k for k in expected if k not in actual)
    changed = sorted(k for k in expected if k in actual and actual[k]["sha256"] != expected[k])
    extra = sorted(k for k in actual if k not in expected)
    return {"app_id": m.get("app_id"), "version": m.get("version"), "files": len(expected),
            "missing": missing, "changed": changed, "extra": extra,
            "ok": not (missing or changed or extra)}
