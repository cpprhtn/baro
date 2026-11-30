"""공용 도우미."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

from .errors import BaroError


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_env() -> dict[str, str]:
    """PYTHON* 환경변수를 뺀 환경. 빌드 머신의 오염이 번들 작업에 섞이지 않게 한다."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}


def run(cmd: list[str], *, kind: str, what: str, hint: str | None = None, cwd: Path | None = None,
        env: dict[str, str] | None = None, timeout: int = 1800) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run([str(c) for c in cmd], capture_output=True, cwd=cwd, env=env, timeout=timeout)
    except FileNotFoundError as e:
        raise BaroError(kind, f"{what}: 실행 파일을 찾을 수 없습니다 ({cmd[0]})", hint=hint) from e
    except subprocess.TimeoutExpired as e:
        raise BaroError(kind, f"{what}: 시간 초과({timeout}초)", hint=hint) from e
    p.stdout_text = decode(p.stdout)  # type: ignore[attr-defined]
    p.stderr_text = decode(p.stderr)  # type: ignore[attr-defined]
    if p.returncode != 0:
        tail = (p.stderr_text or p.stdout_text)[-2000:]  # type: ignore[attr-defined]
        raise BaroError(kind, f"{what} 실패 (exit {p.returncode})", hint=hint, detail=tail)
    return p


def decode(b: bytes) -> str:
    for enc in ("utf-8", "cp949", "latin-1"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "replace")


def iter_files(root: Path):
    for p in sorted(root.rglob("*")):
        if p.is_file():
            yield p


def is_pe(path: Path) -> bool:
    return path.suffix.lower() in (".exe", ".dll", ".pyd", ".drv", ".sys")
