"""baro가 생성한 관리 명령 입구. 루트 run.cmd가 호출한다. 직접 수정하지 마세요.

  run.cmd <명령> [인자...]     [project.scripts]의 명령(예: mysite-manage migrate)
  run.cmd -m <모듈> [인자...]  python -m과 같음
"""
import __baro_boot__  # noqa: F401  공통 부트스트랩(데이터 경로, .pth, stdout)
import importlib
import runpy
import sys

COMMANDS: dict = {}   # baro:commands  (baro build가 [project.scripts]로 채운다)


def _usage(code: int) -> int:
    print("사용: run.cmd <명령> [인자...]  또는  run.cmd -m <모듈> [인자...]")
    print("명령: " + (", ".join(sorted(COMMANDS)) or "(없음 - pyproject.toml의 [project.scripts]에 정의)"))
    return code


def main() -> int:
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        return _usage(0 if a else 2)
    if a[0] == "-m":
        if len(a) < 2:
            return _usage(2)
        sys.argv = [a[1], *a[2:]]
        runpy.run_module(a[1], run_name="__main__", alter_sys=True)
        return 0
    if a[0] not in COMMANDS:
        print(f"알 수 없는 명령: {a[0]}", file=sys.stderr)
        return _usage(2)
    module, _, attr = COMMANDS[a[0]].partition(":")
    sys.argv = [a[0], *a[1:]]
    obj = importlib.import_module(module)
    for part in attr.split("."):
        obj = getattr(obj, part)
    r = obj()
    return r if isinstance(r, int) else 0


if __name__ == "__main__":
    sys.exit(main())
