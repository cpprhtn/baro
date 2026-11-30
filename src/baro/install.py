"""uv로 잠긴 의존성과 프로젝트 wheel을 번들의 site-packages에 설치한다.

- 의존성: uv.lock에서 해시 포함 requirements로 내보내 --require-hashes·--only-binary로 설치(휠만)
- 프로젝트: uv build로 wheel을 만들어 --no-deps로 설치(편집 설치 아님)
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from .config import BaroConfig
from .errors import BaroError
from .util import clean_env, run, sha256_file


def uv_exe() -> str:
    uv = shutil.which("uv")
    if not uv:
        raise BaroError("install", "uv를 찾을 수 없습니다.", hint="https://docs.astral.sh/uv/ 에서 uv를 설치하세요.")
    return uv


def check_lock(cfg: BaroConfig) -> str:
    lock = cfg.project_dir / "uv.lock"
    if not lock.exists():
        raise BaroError("lock", "uv.lock이 없습니다.", hint=f"프로젝트 폴더에서 `uv lock`을 먼저 실행하세요: {cfg.project_dir}")
    run([uv_exe(), "lock", "--check", "--project", cfg.project_dir], kind="lock",
        what="uv.lock 최신 여부 확인", hint="pyproject.toml이 바뀌었습니다. `uv lock`을 다시 실행하세요.",
        env=clean_env())
    return sha256_file(lock)


def install(cfg: BaroConfig, site_packages: Path, python_exe: Path) -> dict:
    uv = uv_exe()
    env = clean_env()
    site_packages.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="baro-build-") as td:
        td = Path(td)
        reqs = td / "requirements.txt"
        run([uv, "export", "--project", cfg.project_dir, "--frozen", "--no-dev", "--no-emit-project",
             "--format", "requirements-txt", "-o", reqs], kind="install", what="잠긴 의존성 내보내기", env=env)
        n_deps = sum(1 for line in reqs.read_text(encoding="utf-8").splitlines()
                     if line and not line.startswith((" ", "#", "-")))
        if n_deps:
            run([uv, "pip", "install", "--target", site_packages, "--python", python_exe,
                 "--only-binary", ":all:", "--require-hashes", "--no-deps", "-r", reqs],
                kind="install", what="의존성 설치(휠 전용, 해시 검증)", env=env,
                hint="sdist만 있는 패키지는 v0.1에서 지원하지 않습니다. 빌드 PC에서 휠을 만들어 사내 인덱스에 올리세요.")
        wheel_dir = td / "wheel"
        run([uv, "build", "--wheel", "--project", cfg.project_dir, "-o", wheel_dir],
            kind="install", what="프로젝트 wheel 빌드", env=env)
        wheels = list(wheel_dir.glob("*.whl"))
        if len(wheels) != 1:
            raise BaroError("install", f"프로젝트 wheel이 1개가 아닙니다: {[w.name for w in wheels]}")
        run([uv, "pip", "install", "--target", site_packages, "--python", python_exe, "--no-deps", wheels[0]],
            kind="install", what="프로젝트 설치", env=env)
        return {"dependencies": n_deps, "project_wheel": wheels[0].name}
