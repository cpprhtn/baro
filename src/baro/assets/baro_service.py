"""baro 감독기. 번들의 app\\__baro_service__.py로 복사된다(표준 라이브러리 + ctypes만 사용).

    python.exe -B app\\__baro_service__.py serve        상시 실행: 죽으면 재시작, 로그, 정상 종료
    python.exe -B app\\__baro_service__.py once         한 번 실행(예약 작업), 결과를 run\\last-job.json에
    python.exe -B app\\__baro_service__.py foreground   serve와 같고 로그를 콘솔에도 출력(시험·문제 확인용)

경로: 이 파일은 <bundle>\\app\\. 번들이 <root>\\releases\\<ver>\\ 안에 있으면 root는 그 위,
아니면 <bundle>-root\\(개발용). run\\ logs\\ data\\는 root 아래(서비스 계정이 쓸 수 있는 곳).

정상 종료: 감독기는 run\\stop.request({"nonce": ...})가 자기 nonce일 때만 받는다. 그러면 자식에게
BARO_STOP_FILE로 알려 준 파일을 만들고(자식의 __baro_boot__가 SIGINT를 낸다), stop_timeout 안에
안 끝나면 Job Object로 프로세스 트리를 끝낸다. stop을 요청한 뒤의 종료는 종료 코드와 상관없이 정상이다.
"""
from __future__ import annotations

import ctypes
import json
import msvcrt
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

BUNDLE = Path(__file__).resolve().parent.parent
if os.environ.get("BARO_SERVICE_ROOT"):
    ROOT = Path(os.environ["BARO_SERVICE_ROOT"])
elif BUNDLE.parent.name.lower() == "releases":
    ROOT = BUNDLE.parent.parent
else:
    ROOT = BUNDLE.parent / f"{BUNDLE.name}-root"
RUN, LOGS, DATA = ROOT / "run", ROOT / "logs", ROOT / "data"

DEFAULTS = {"restart": "always", "stop_timeout": 20, "log_days": 14, "log_part_mb": 20, "log_day_mb": 200}
BACKOFF_MAX, STABLE_SEC, POLL = 60.0, 600.0, 0.25

# ---------------------------------------------------------------- Win32 (Job Object, 프로세스)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
CREATE_NO_WINDOW, CREATE_SUSPENDED = 0x08000000, 0x00000004
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JobObjectExtendedLimitInformation = 0x2000, 9
SYNCHRONIZE, WAIT_OBJECT_0 = 0x00100000, 0


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]


class _BASIC_LIMIT(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _EXT_LIMIT(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BASIC_LIMIT), ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


k32.CreateJobObjectW.restype = wintypes.HANDLE
k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
k32.OpenProcess.restype = wintypes.HANDLE
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.CloseHandle.argtypes = [wintypes.HANDLE]
ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]


def _new_job() -> int:
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = _EXT_LIMIT()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)):
        err = ctypes.get_last_error()
        k32.CloseHandle(job)
        raise ctypes.WinError(err)
    return job


def _spawn_in_job(cmd: list[str], env: dict, cwd: Path) -> tuple[subprocess.Popen, int]:
    """일시 정지로 띄워 Job에 넣은 뒤 재개한다(Job 밖에서 손자 프로세스가 생기는 틈이 없게)."""
    job = _new_job()
    try:
        p = subprocess.Popen(cmd, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED)
    except BaseException:
        k32.CloseHandle(job)
        raise
    if not k32.AssignProcessToJobObject(job, int(p._handle)):
        err = ctypes.get_last_error()
        p.kill()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            pass
        k32.CloseHandle(job)
        raise ctypes.WinError(err)
    ntdll.NtResumeProcess(int(p._handle))
    return p, job


# ---------------------------------------------------------------- 파일·잠금

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def write_json(path: Path, data: dict) -> bool:
    """상태 파일 쓰기. 읽는 쪽(service status, 백신 등)이 삭제 공유 없이 잠깐 열고 있으면 os.replace가
    PermissionError로 실패한다. 잠깐 다시 해 보고, 그래도 안 되면 포기한다: 상태 파일 하나 때문에
    감독기가 오류로 끝나며 앱을 죽이지 않게(다음 상태 변화 때 다시 쓴다)."""
    text = json.dumps(data, ensure_ascii=False, indent=1)
    tmp = path.with_name(path.name + ".tmp")
    for i in range(8):
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.05 * (i + 1))
    return False


class FileLock:
    """OS 바이트 잠금(msvcrt.locking). 프로세스가 죽으면 OS가 풀어 준다. 핸들은 상속되지 않는다(PEP 446)."""

    def __init__(self, path: Path):
        self.path, self.f = path, None

    def acquire(self) -> bool:
        try:
            self.f = open(self.path, "a+b")
            self.f.seek(0)
            msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            if self.f:
                self.f.close()
            self.f = None
            return False

    def release(self) -> None:
        if self.f:
            try:
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.f.close()
            self.f = None


def maintenance_in_progress() -> bool:
    """apply가 run\\maintenance.lock을 공유 없이(배타) 열고 있으면 열 수 없다."""
    p = RUN / "maintenance.lock"
    if not p.exists():
        return False
    try:
        with open(p, "rb"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 로그

_PART_NO = re.compile(r"[0-9]{1,9}")


class LogSink:
    """날짜별·크기별 조각 로그. 하루 총량을 넘으면 그날 가장 오래된 조각부터 지운다(최근 기록 보존)."""

    def __init__(self, prefix: str, cfg: dict, echo: bool):
        self.prefix, self.echo = prefix, echo
        self.part_max = cfg["log_part_mb"] * 2**20
        self.day_max = cfg["log_day_mb"] * 2**20
        self.days = cfg["log_days"]
        self.lock = threading.Lock()
        self.f = None
        self.day = ""
        LOGS.mkdir(parents=True, exist_ok=True)
        self._prune_old()

    def _parts(self, day: str) -> list[Path]:
        # <prefix>-<날짜>.<번호>.log만(손으로 만든 다른 이름의 파일이 있어도 감독기가 죽지 않게), 번호 순
        parts = [p for p in LOGS.glob(f"{self.prefix}-{day}.*.log") if _PART_NO.fullmatch(p.name.rsplit(".", 2)[-2])]
        return sorted(parts, key=lambda p: int(p.name.rsplit(".", 2)[-2]))

    def _open(self, day: str) -> None:
        if self.f:
            self.f.close()
        parts = self._parts(day)
        n = int(parts[-1].name.rsplit(".", 2)[-2]) if parts else 0
        if not parts or parts[-1].stat().st_size >= self.part_max:
            n += 1
        self.day = day
        self.f = open(LOGS / f"{self.prefix}-{day}.{n:04d}.log", "ab")

    def _prune_old(self) -> None:
        cutoff = time.time() - self.days * 86400
        for p in LOGS.glob(f"{self.prefix}-*.log"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass

    def _enforce_day_cap(self) -> None:
        parts = self._parts(self.day)
        total = sum(p.stat().st_size for p in parts)
        for p in parts[:-1]:      # 쓰고 있는 마지막 조각은 남긴다
            if total <= self.day_max:
                break
            total -= p.stat().st_size
            try:
                p.unlink()
            except OSError:
                pass

    def write(self, text: str) -> None:
        line = f"{_now()} {text.rstrip()}\n"
        data = line.encode("utf-8", "backslashreplace")
        with self.lock:
            day = datetime.now().strftime("%Y%m%d")
            if day != self.day or self.f is None:
                self._open(day)
                self._prune_old()
            elif self.f.tell() + len(data) > self.part_max:
                self._open(day)
                self._enforce_day_cap()
            self.f.write(data)
            self.f.flush()
        if self.echo:
            try:
                sys.stdout.write(line)
                sys.stdout.flush()
            except Exception:
                pass

    def close(self) -> None:
        with self.lock:
            if self.f:
                self.f.close()
                self.f = None


def _pump(stream, sink: LogSink) -> None:
    for raw in iter(stream.readline, b""):
        sink.write(raw.decode("utf-8", "replace"))


# ---------------------------------------------------------------- 감독기

def load_config() -> tuple[dict, dict]:
    m = {}
    mp = BUNDLE / "manifest.json"
    if mp.exists():
        m = json.loads(mp.read_text(encoding="utf-8"))
    cfg = {**DEFAULTS, **(m.get("service") or {})}
    if os.environ.get("BARO_SERVICE_CONFIG"):            # 시험용 덮어쓰기
        cfg.update(json.loads(os.environ["BARO_SERVICE_CONFIG"]))
    return cfg, m


def python_flags() -> list[str]:
    """[tool.baro] utf8_mode 등 번들 python 실행 옵션(app\\__baro_pyflags__.txt). 허용한 옵션만 쓴다."""
    f = BUNDLE / "app" / "__baro_pyflags__.txt"
    if not f.exists():
        return []
    flags = f.read_text(encoding="ascii").split()
    return flags if flags == ["-X", "utf8"] else []


def child_command() -> list[str]:
    if os.environ.get("BARO_SERVICE_CHILD"):             # 시험용: JSON 배열
        return json.loads(os.environ["BARO_SERVICE_CHILD"])
    return [str(BUNDLE / "runtime" / "python.exe"), *python_flags(), "-u", "-B", str(BUNDLE / "app" / "__baro_main__.py")]


class Supervisor:
    def __init__(self, mode: str):
        self.mode = mode
        self.cfg, m = load_config()
        self.version = m.get("version", "dev")
        self.app_id = m.get("app_id", BUNDLE.name)
        self.nonce = secrets.token_hex(8)
        self.sink = LogSink("job" if mode == "once" else "service", self.cfg, echo=(mode == "foreground"))
        self.child: subprocess.Popen | None = None
        self.job = None
        self.restarts = 0
        self.stopping = False
        self.parent = None
        if os.environ.get("BARO_WATCH_PARENT") == "1":    # 작업 스케줄러가 cmd만 죽이는 경우 대비
            h = k32.OpenProcess(SYNCHRONIZE, False, os.getppid())
            self.parent = h or None

    # ---- 상태
    def log(self, msg: str) -> None:
        self.sink.write(f"[baro] {msg}")

    def state(self, status: str, **extra) -> None:
        if not write_json(RUN / ("last-job.json" if self.mode == "once" else "service.json"), {
            "status": status, "mode": self.mode, "app_id": self.app_id, "version": self.version,
            "pid": os.getpid(), "child_pid": self.child.pid if self.child else None, "nonce": self.nonce,
            "restarts": self.restarts, "updated": _now(), **extra}):
            self.log(f"상태 파일(run\\service.json)을 쓰지 못했습니다(다른 프로세스가 열고 있음). 상태: {status}")

    def stop_requested(self) -> bool:
        if self.stopping:
            return True
        p = RUN / "stop.request"
        if p.exists():
            try:
                if json.loads(p.read_text(encoding="utf-8")).get("nonce") == self.nonce:
                    self.log("정지 요청을 받았습니다.")
                    self.stopping = True
                    return True
            except (OSError, ValueError):
                pass
        if self.parent and k32.WaitForSingleObject(self.parent, 0) == WAIT_OBJECT_0:
            self.log("부모 프로세스(작업 스케줄러의 cmd)가 끝나 정지합니다.")
            self.stopping = True
            return True
        return False

    # ---- 자식
    def start_child(self) -> None:
        DATA.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.pop("BARO_WATCH_PARENT", None)
        env["BARO_DATA"] = str(DATA)
        self.child_stop = RUN / f"child-{self.nonce}-{self.restarts}.stop"
        env["BARO_STOP_FILE"] = str(self.child_stop)
        self.child, self.job = _spawn_in_job(child_command(), env, DATA)
        self.reader = threading.Thread(target=_pump, args=(self.child.stdout, self.sink), daemon=True)
        self.reader.start()
        self.log(f"시작: {self.app_id} {self.version} (자식 pid {self.child.pid})")

    def end_child(self, rc: int) -> None:
        self.reader.join(timeout=2)        # 손자가 파이프를 물고 있으면 EOF가 안 온다 → 잠깐만 기다림
        if self.job:
            k32.TerminateJobObject(self.job, 1)   # 남은 손자 정리
            k32.CloseHandle(self.job)
            self.job = None
        try:
            self.child.stdout.close()
        except OSError:
            pass
        try:
            self.child_stop.unlink(missing_ok=True)
        except OSError:
            pass

    def graceful_stop(self) -> int:
        self.child_stop.write_text(self.nonce, encoding="ascii")
        deadline = time.monotonic() + self.cfg["stop_timeout"]
        while time.monotonic() < deadline:
            rc = self.child.poll()
            if rc is not None:
                self.log(f"정상 종료(코드 {rc}).")
                return rc
            time.sleep(POLL)
        self.log(f"{self.cfg['stop_timeout']}초 안에 끝나지 않아 프로세스 트리를 종료합니다.")
        k32.TerminateJobObject(self.job, 1)
        return self.child.wait(10)

    def run_child_once(self) -> int | None:
        """자식 하나를 끝날 때까지 돌린다. 정지 요청으로 끝났으면 None."""
        self.start_child()
        self.state("running")
        while True:
            rc = self.child.poll()
            if rc is not None:
                self.end_child(rc)
                return rc
            if self.stop_requested():
                self.graceful_stop()
                self.end_child(0)
                return None
            time.sleep(POLL)

    # ---- 모드
    def serve(self) -> int:
        backoff = 1.0
        while True:
            started = time.monotonic()
            rc = self.run_child_once()
            if rc is None:
                return 0
            ran = time.monotonic() - started
            if rc == 0 and self.cfg["restart"] == "on-failure":
                self.log("종료 코드 0, restart=on-failure라 다시 띄우지 않습니다.")
                return 0
            if ran >= STABLE_SEC:
                backoff = 1.0
            self.restarts += 1
            self.log(f"자식이 종료됐습니다(코드 {rc}, {ran:.0f}초 실행). {backoff:.0f}초 뒤 다시 시작합니다(재시작 {self.restarts}회).")
            self.state("backoff", last_exit=rc)
            end = time.monotonic() + backoff
            while time.monotonic() < end:
                if self.stop_requested():
                    return 0
                time.sleep(POLL)
            backoff = min(backoff * 2, BACKOFF_MAX)

    def once(self) -> int:
        started = _now()
        rc = self.run_child_once()
        self.state("finished", started=started, exit_code=rc, stopped=(rc is None))
        self.log(f"작업 종료(코드 {rc}).")
        return 0 if rc is None else rc


def main(argv: list[str]) -> int:
    for s in (sys.stdout, sys.stderr):      # 격리 모드라 PYTHONIOENCODING이 안 먹는다
        if s is not None and hasattr(s, "reconfigure"):
            try:
                s.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)
            except Exception:
                pass
    mode = argv[1] if len(argv) > 1 else ""
    if mode not in ("serve", "once", "foreground"):
        print(__doc__)
        return 2
    for d in (RUN, LOGS, DATA):
        d.mkdir(parents=True, exist_ok=True)
    lock = FileLock(RUN / ("job.lock" if mode == "once" else "service.lock"))
    if not lock.acquire():
        print("이미 실행 중입니다(잠금 사용 중).", file=sys.stderr)
        return 0
    if maintenance_in_progress():
        lock.release()
        print("업데이트 중이라 시작하지 않습니다(maintenance.lock).", file=sys.stderr)
        return 0
    sup = None
    try:
        sup = Supervisor(mode)
        for p in RUN.glob("child-*.stop"):      # 이전 실행이 남긴 정지 파일
            p.unlink(missing_ok=True)
        sr = RUN / "stop.request"
        if sr.exists():
            sr.unlink(missing_ok=True)          # 이전 인스턴스에 보낸 요청(새 nonce와 맞을 수 없음)
        if (ROOT / "pending.json").exists():
            sup.log("경고: pending.json이 있습니다(전환 중 끊김). 관리자 baro-apply recover로 정리하세요.")
        rc = sup.once() if mode == "once" else sup.serve()
        if mode != "once":
            sup.state("stopped")
        return rc
    except KeyboardInterrupt:                    # foreground에서 Ctrl+C
        if sup and sup.child and sup.child.poll() is None:
            sup.graceful_stop()
            sup.end_child(0)
        if sup:
            sup.state("stopped")
        return 0
    except Exception:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOGS / "supervisor.log", "a", encoding="utf-8") as f:
            f.write(f"{_now()} 감독기 오류\n{traceback.format_exc()}\n")
        if sup and sup.job:
            k32.TerminateJobObject(sup.job, 1)
        return 70
    finally:
        if sup:
            sup.sink.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
