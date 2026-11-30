"""pyproject.toml의 [project]와 [tool.baro]를 읽는다. 새 설정 파일은 만들지 않는다."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import BaroError

PROFILES = ("gui", "service", "job")
_PY_EXACT = re.compile(r"^3\.(\d+)\.(\d+)$")
_ENTRY = re.compile(r"^[A-Za-z_][\w.]*(:[A-Za-z_]\w*)?$")


@dataclass
class BaroConfig:
    project_dir: Path
    name: str
    version: str
    app_id: str
    python: str
    entry: str
    profile: str
    prune_tests: bool = True
    exclude: list[str] = field(default_factory=list)

    @property
    def entry_module(self) -> str:
        return self.entry.split(":")[0]

    @property
    def entry_func(self) -> str | None:
        return self.entry.split(":")[1] if ":" in self.entry else None

    @property
    def python_tag(self) -> str:
        """'3.14.10' -> '314'"""
        major, minor = self.python.split(".")[:2]
        return f"{major}{minor}"


def load_config(project_dir: Path) -> BaroConfig:
    project_dir = project_dir.resolve()
    pp = project_dir / "pyproject.toml"
    if not pp.exists():
        raise BaroError("config", f"pyproject.toml이 없습니다: {pp}",
                        hint="프로젝트 루트(pyproject.toml이 있는 폴더)를 지정하세요.")
    try:
        data = tomllib.loads(pp.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise BaroError("config", f"pyproject.toml 구문 오류: {e}") from e

    project = data.get("project", {})
    tool = data.get("tool", {}).get("baro")
    if tool is None:
        raise BaroError("config", "[tool.baro] 설정이 없습니다.",
                        hint='pyproject.toml에 추가하세요:\n[tool.baro]\npython = "3.14.10"\n'
                             'entry = "mypkg.app:main"\nprofile = "gui"   # gui | service | job')
    name = project.get("name")
    version = project.get("version")
    if not name or not version:
        raise BaroError("config", "[project]의 name과 version이 필요합니다(정적 값).",
                        hint="dynamic version은 v0.1에서 지원하지 않습니다.")

    python = str(tool.get("python", ""))
    if not _PY_EXACT.match(python):
        raise BaroError("config", f'[tool.baro] python은 정확한 버전이어야 합니다(받은 값: "{python}").',
                        hint='재현 빌드를 위해 "3.14.10"처럼 패치 버전까지 고정하세요.')
    entry = str(tool.get("entry", ""))
    if not _ENTRY.match(entry):
        raise BaroError("config", f'[tool.baro] entry 형식이 잘못됐습니다(받은 값: "{entry}").',
                        hint='"패키지.모듈:함수" 또는 "패키지.모듈" 형식으로 쓰세요. 예: "vision_hmi.app:main"')
    profile = str(tool.get("profile", ""))
    if profile not in PROFILES:
        raise BaroError("config", f'[tool.baro] profile은 {"/".join(PROFILES)} 중 하나여야 합니다(받은 값: "{profile}").',
                        hint="v0.1은 프로파일을 자동 감지하지 않습니다(숨은 마법 금지). 명시적으로 선언하세요.")
    app_id = str(tool.get("app_id", name))
    exclude = [str(x) for x in tool.get("exclude", [])]
    return BaroConfig(project_dir=project_dir, name=name, version=str(version), app_id=app_id,
                      python=python, entry=entry, profile=profile,
                      prune_tests=bool(tool.get("prune_tests", True)), exclude=exclude)
