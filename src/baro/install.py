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
    sdist_only = sdist_only_packages(lock)
    if sdist_only:
        raise BaroError("lock", f"휠 없이 소스(sdist)만 있는 패키지가 {len(sdist_only)}개 있습니다: {', '.join(sdist_only)}",
                        hint="baro는 휠만 설치합니다(빌드 PC마다 결과가 달라지지 않게). 같은 기능의 휠 있는 패키지로 바꾸거나, "
                             "휠을 직접 만들어 사내 인덱스에 올린 뒤 `uv lock`을 다시 하세요.")
    return sha256_file(lock)


def sdist_only_packages(lock: Path) -> list[str]:
    """uv.lock에서 레지스트리 출처인데 wheels 항목이 없는 패키지(=이번 빌드에서 설치 불가)."""
    import tomllib
    data = tomllib.loads(lock.read_text(encoding="utf-8"))
    return sorted(f"{p['name']}=={p.get('version', '?')}" for p in data.get("package", [])
                  if "registry" in p.get("source", {}) and not p.get("wheels"))


def install(cfg: BaroConfig, site_packages: Path, python_exe: Path) -> dict:
    uv = uv_exe()
    env = clean_env()
    site_packages.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="baro-build-") as td:
        td = Path(td)
        # pylock.toml: 휠마다 정확한 URL·해시가 들어 있어 별도 인덱스(예: PyTorch CUDA)도 그대로 설치된다.
        # requirements.txt로 내보내면 인덱스 정보가 빠져 torch==x+cu132 같은 패키지를 못 찾는다(E12).
        lock = td / "pylock.toml"
        run([uv, "export", "--project", cfg.project_dir, "--frozen", "--no-dev", "--no-emit-project",
             "--format", "pylock.toml", "-o", lock], kind="install", what="잠긴 의존성 내보내기", env=env)
        import tomllib
        n_deps = len(tomllib.loads(lock.read_text(encoding="utf-8")).get("packages", []))
        if n_deps:
            run([uv, "pip", "install", "--target", site_packages, "--python", python_exe,
                 "--only-binary", ":all:", "--no-deps", "-r", lock],
                kind="install", what="의존성 설치(휠 전용, 해시 검증)", env=env,
                hint="휠 다운로드·해시 검증 실패입니다. 네트워크·사내 인덱스 접근과 uv.lock이 최신인지 확인하세요.")
        wheel_dir = td / "wheel"
        run([uv, "build", "--wheel", "--project", cfg.project_dir, "-o", wheel_dir],
            kind="install", what="프로젝트 wheel 빌드", env=env)
        wheels = list(wheel_dir.glob("*.whl"))
        if len(wheels) != 1:
            raise BaroError("install", f"프로젝트 wheel이 1개가 아닙니다: {[w.name for w in wheels]}")
        run([uv, "pip", "install", "--target", site_packages, "--python", python_exe, "--no-deps", wheels[0]],
            kind="install", what="프로젝트 설치", env=env)
        return {"dependencies": n_deps, "project_wheel": wheels[0].name}
