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
_VERSION = re.compile(r"^\d+(\.\d+){1,3}$")
_SCRIPT = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_][\w.]*$")
SERVICE_DEFAULTS = {"restart": "always", "stop_timeout": 20, "health_url": "", "health_timeout": 60,
                    "health_status": [200, 399], "pre_start": [], "log_days": 14, "log_part_mb": 20,
                    "log_day_mb": 200}   # 장비 쪽 apply가 [version]으로 순서를 비교한다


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
    health: str = ""          # "" = 진입 모듈 import, "none" = 생략, "모듈:함수" = 호출(0/None/True면 통과)
    data_schema: int = 1      # 데이터 형식이 바뀌면 올린다. 낮아지는 롤백은 장비에서 막힌다
    args: list[str] = field(default_factory=list)          # entry 실행 인자 앞에 붙는 고정 인자
    commands: dict[str, str] = field(default_factory=dict)  # [project.scripts] → run.cmd <이름>
    service: dict = field(default_factory=dict)             # [tool.baro.service] (기본값 채움)
    tkinter: bool | str = "auto"  # "auto" = 앱 코드나 진입 모듈 import가 tkinter를 쓰면 넣음, true = 항상, false = 안 넣음
    utf8_mode: bool = False     # true = 번들 python을 항상 -X utf8(UTF-8 모드)로 실행. 인코딩 없이 파일을 여는 패키지가 cp949에서 깨질 때
    vc_runtime: str = "bundle"  # "bundle" = 번들 밖 VC++ 의존이 있으면 빌드 PC의 VC++ 세트를 runtime\에 넣음, "system" = 대상 PC 설치에 맡김

    @property
    def python_flags(self) -> list[str]:
        """번들 python을 실행하는 모든 곳(launch.cmd, run.cmd, 서비스 자식, 장비 헬스체크·pre_start)에 붙는 옵션."""
        return ["-X", "utf8"] if self.utf8_mode else []

    @property
    def service_spec(self) -> dict:
        return dict(self.service)

    @property
    def health_spec(self) -> dict:
        if self.health == "none":
            return {"type": "none"}
        if self.health:
            mod, func = self.health.split(":")
            return {"type": "call", "module": mod, "function": func}
        return {"type": "import", "module": self.entry_module}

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
    if not _VERSION.match(str(version)):
        raise BaroError("config", f'[project] version은 숫자 형식이어야 합니다(받은 값: "{version}").',
                        hint='장비에서 버전 순서를 비교하므로 "1.2.3"처럼 숫자와 점만 쓰세요(최대 4자리).')
    app_id = str(tool.get("app_id", name))
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", app_id):
        raise BaroError("config", f'app_id에 쓸 수 없는 문자가 있습니다: "{app_id}"', hint="영문·숫자·. _ -만 쓰세요.")
    exclude = [str(x) for x in tool.get("exclude", [])]
    health = str(tool.get("health", ""))
    if health not in ("", "none") and not re.match(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$", health):
        raise BaroError("config", f'[tool.baro] health 형식이 잘못됐습니다(받은 값: "{health}").',
                        hint='"모듈:함수"(0·None·True를 반환하면 통과) 또는 "none". 생략하면 진입 모듈 import로 검사합니다.')
    data_schema = tool.get("data_schema", 1)
    if not isinstance(data_schema, int) or data_schema < 1:
        raise BaroError("config", f"[tool.baro] data_schema는 1 이상의 정수여야 합니다(받은 값: {data_schema!r}).")
    args = tool.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise BaroError("config", "[tool.baro] args는 문자열 목록이어야 합니다.", hint='예: args = ["myapi.app:app", "--port", "8000"]')
    commands = {}
    for name, target in (project.get("scripts") or {}).items():
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", str(name)) or not _SCRIPT.match(str(target)):
            raise BaroError("config", f'[project.scripts]의 "{name} = {target}" 형식을 지원하지 않습니다.',
                            hint='"모듈:함수" 형식만 씁니다(extras 표기 [..] 없이).')
        commands[str(name)] = str(target)
    service = _load_service(tool.get("service", {}), commands)
    vc_runtime = str(tool.get("vc_runtime", "bundle"))
    if vc_runtime not in ("bundle", "system"):
        raise BaroError("config", f'[tool.baro] vc_runtime은 "bundle" 또는 "system"이어야 합니다(받은 값: "{vc_runtime}").')
    utf8_mode = tool.get("utf8_mode", False)
    if not isinstance(utf8_mode, bool):
        raise BaroError("config", f"[tool.baro] utf8_mode는 true 또는 false입니다(받은 값: {utf8_mode!r}).")
    tkinter = tool.get("tkinter", "auto")
    if tkinter not in (True, False, "auto"):
        raise BaroError("config", f'[tool.baro] tkinter는 true, false, "auto" 중 하나입니다(받은 값: {tkinter!r}).')
    return BaroConfig(project_dir=project_dir, name=name, version=str(version), app_id=app_id,
                      python=python, entry=entry, profile=profile,
                      prune_tests=bool(tool.get("prune_tests", True)), exclude=exclude,
                      health=health, data_schema=data_schema, vc_runtime=vc_runtime, tkinter=tkinter, utf8_mode=utf8_mode,
                      args=list(args), commands=commands, service=service)


def _load_service(raw, commands: dict[str, str]) -> dict:
    """[tool.baro.service] 검증 + 기본값. 서비스·예약 작업 감독기와 장비 쪽 apply가 매니페스트로 읽는다."""
    if not isinstance(raw, dict):
        raise BaroError("config", "[tool.baro.service]는 표(table)여야 합니다.")
    unknown = set(raw) - set(SERVICE_DEFAULTS)
    if unknown:
        raise BaroError("config", f"[tool.baro.service]에 모르는 설정: {', '.join(sorted(unknown))}",
                        hint="쓸 수 있는 설정: " + ", ".join(SERVICE_DEFAULTS))
    s = {**SERVICE_DEFAULTS, **raw}
    if s["restart"] not in ("always", "on-failure"):
        raise BaroError("config", '[tool.baro.service] restart는 "always" 또는 "on-failure"입니다.')
    for k in ("stop_timeout", "health_timeout", "log_days", "log_part_mb", "log_day_mb"):
        if not isinstance(s[k], int) or isinstance(s[k], bool) or s[k] < 1:
            raise BaroError("config", f"[tool.baro.service] {k}는 1 이상의 정수여야 합니다.")
    if s["log_part_mb"] > s["log_day_mb"]:
        raise BaroError("config", "[tool.baro.service] log_part_mb는 log_day_mb보다 클 수 없습니다.")
    url = s["health_url"]
    if url and not re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?(/\S*)?$", url):
        raise BaroError("config", f"[tool.baro.service] health_url은 이 PC 주소여야 합니다: {url}",
                        hint='예: "http://127.0.0.1:8000/health" (장비가 프록시 없이 직접 확인)')
    st = s["health_status"]
    if not (isinstance(st, list) and len(st) == 2 and all(isinstance(x, int) for x in st) and 100 <= st[0] <= st[1] <= 599):
        raise BaroError("config", "[tool.baro.service] health_status는 [최소, 최대] 상태 코드입니다. 예: [200, 399]")
    pre = s["pre_start"]
    if not isinstance(pre, list) or not all(isinstance(x, str) for x in pre):
        raise BaroError("config", "[tool.baro.service] pre_start는 문자열 목록입니다.",
                        hint='예: pre_start = ["mysite-manage", "migrate", "--noinput"]')
    if pre and not (pre[0] in commands or (pre[0] == "-m" and len(pre) > 1)):
        raise BaroError("config", f'[tool.baro.service] pre_start의 첫 항목 "{pre[0]}"이 [project.scripts]에 없습니다.',
                        hint='[project.scripts]에 정의한 명령 이름이나 "-m", "<모듈>"로 시작하세요.')
    return s
