"""baro가 생성한 공통 부트스트랩(진입점·관리 명령·서비스 자식이 먼저 import). 직접 수정하지 마세요."""
import os
import site
import sys
import threading
from pathlib import Path

BUNDLE = Path(__file__).resolve().parent.parent
APP_ID = "{app_id}"   # baro build가 채운다


def _data_dir() -> Path:
    env = os.environ.get("BARO_DATA")
    if env:
        return Path(env)
    if BUNDLE.parent.name.lower() == "releases":        # app-root/releases/<ver>/ 구조
        return BUNDLE.parent.parent / "data"
    return BUNDLE.parent / f"{APP_ID}-data"


DATA = _data_dir()
# 번들은 불변: 라이브러리 캐시는 번들 밖 data/cache로 돌린다.
for _key, _sub in (("MPLCONFIGDIR", "matplotlib"), ("TORCH_HOME", "torch"),
                   ("HF_HOME", "huggingface"), ("XDG_CACHE_HOME", "xdg")):
    os.environ.setdefault(_key, str(DATA / "cache" / _sub))
os.environ.setdefault("BARO_BUNDLE", str(BUNDLE))
os.environ.setdefault("BARO_DATA_DIR", str(DATA))
sys.dont_write_bytecode = True
# 번들 site-packages의 .pth(import 줄 포함)를 표준 방식으로 처리. 사용자 site는 처리하지 않는다.
site.addsitedir(str(BUNDLE / "site-packages"))

# ._pth 격리 모드라 PYTHONIOENCODING·PYTHONUNBUFFERED가 무시된다. 파이프·파일로 나갈 때
# 코드 페이지(cp949)로 못 쓰는 문자에 앱이 죽지 않고, 로그가 줄 단위로 바로 나가게 한다.
for _s in (sys.stdout, sys.stderr):
    if _s is not None and hasattr(_s, "reconfigure"):
        try:
            _s.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)
        except Exception:
            pass


def _watch_stop(path: str) -> None:
    # 서비스 감독기가 이 파일을 만들면 메인 스레드에 SIGINT를 보낸다(uvicorn·waitress가 정상 종료하는 경로).
    import _thread
    import signal
    import time
    while not os.path.exists(path):
        time.sleep(0.25)
    _thread.interrupt_main(signal.SIGINT)


if os.environ.get("BARO_STOP_FILE"):
    threading.Thread(target=_watch_stop, args=(os.environ["BARO_STOP_FILE"],), daemon=True,
                     name="baro-stop").start()
