"""baro 서버 모드 예제. 데이터는 BARO_DATA_DIR(앱 루트의 data\) 아래에 둔다."""
import contextlib
import os
from importlib.metadata import version
from pathlib import Path

from fastapi import FastAPI

VERSION = version("fastapi-service")
DATA = Path(os.environ.get("BARO_DATA_DIR", "."))


@contextlib.asynccontextmanager
async def lifespan(app):
    print(f"시작: {VERSION}, 데이터 {DATA}", flush=True)   # 로그는 stdout으로 → logs\service-*.log
    yield
    print("정상 종료", flush=True)


app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health():
    return {"ok": True, "version": VERSION}
