"""`baro fleet`: 장비들이 공유 폴더에 남긴 상태 보고(update -ReportTo)를 모아 본다.

보고는 정보용이다. 공유에 쓸 수 있는 사람이 위조할 수 있으므로:
  - "뒤처짐"은 보고끼리가 아니라 서명된 채널 인덱스의 버전과 비교한다(가짜 보고 하나로 판단이 흔들리지 않게).
  - "오래됨"은 장비 시계가 아니라 보고 파일의 공유 쪽 수정 시각으로 판단한다.
  - 채널 인덱스는 --pubkey(장비 키트와 같은 공개키)로 확인한다. 없으면 인덱스 안의 서명 키로만 확인하므로
    공유에 쓸 수 있는 사람이 자기 키로 만든 인덱스로 "뒤처짐"을 꾸밀 수 있다(결과에 경고).
  - 문자열의 제어 문자를 지우고 길이를 자르며, 크기 상한을 넘거나 깨진 파일은 건너뛴다.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .errors import BaroError
from .publish import CHANNEL_TYPE, read_index

MAX_REPORT_BYTES = 256 * 1024
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _s(v, n: int = 200) -> str:
    return _CTRL.sub("", str(v if v is not None else ""))[:n]


_VERSION = re.compile(r"^\d{1,9}(\.\d{1,9}){1,3}$")   # 장비(baro-apply.ps1 $VersionPattern)와 같은 규칙
MAX_RUNNING = 20


def _vkey(v) -> tuple | None:
    """버전 비교 키(1.2 = 1.2.0). 형식이 아니면 None(위조·깨진 보고로 비교가 흔들리지 않게)."""
    if not isinstance(v, str) or not _VERSION.match(v):
        return None
    parts = [int(x) for x in v.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def _int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def channel_versions(channel: Path, pubkeys: list[Path] | None = None) -> dict[str, dict]:
    """채널 폴더의 인덱스 → app_id: {version, seq}. pubkeys가 있으면 그 키로 서명된 것만."""
    out = {}
    for p in sorted(channel.glob("*.channel.json")):
        try:
            idx = read_index(p, pubkeys)
        except BaroError:
            continue
        if idx.get("type") == CHANNEL_TYPE:
            out[_s(idx["app_id"], 100)] = {"version": _s(idx["version"], 40), "seq": idx.get("seq")}
    return out


def fleet(reports: Path, *, channel: Path | None = None, stale_hours: float = 24,
          pubkeys: list[Path] | None = None) -> dict:
    if not reports.is_dir():
        raise BaroError("usage", f"보고 폴더가 없습니다: {reports}")
    chan = channel_versions(channel, pubkeys) if channel else {}
    warnings = []
    if channel and not pubkeys:
        warnings.append("--pubkey 없이 채널 인덱스를 확인했습니다(인덱스 안의 서명 키로만). 장비 키트와 같은 공개키를 --pubkey로 주세요.")
    now = time.time()
    rows, bad = [], []
    for p in sorted(reports.glob("*.json")):
        try:
            if p.stat().st_size > MAX_REPORT_BYTES:
                raise ValueError("너무 큼")
            r = json.loads(p.read_text(encoding="utf-8-sig"))
            if not isinstance(r, dict) or r.get("type") != "baro-status":
                raise ValueError("baro 상태 보고가 아님")
        except Exception as e:  # noqa: BLE001  보고 하나가 깨져도 나머지는 본다
            bad.append({"file": _s(p.name), "error": _s(e)})
            continue
        app = _s(r.get("app_id"), 100)
        cur = _s(r.get("current"), 40)
        last = r.get("last_result") if isinstance(r.get("last_result"), dict) else {}
        age_h = (now - p.stat().st_mtime) / 3600
        flags = []
        if age_h > stale_hours:
            flags.append(f"오래됨({age_h:.0f}시간)")
        code = _int(last.get("code"))
        failing = r.get("failing") if isinstance(r.get("failing"), dict) else None
        f_code = _int(failing.get("code")) if failing else None
        f_count = _int(failing.get("count")) if failing else None
        if code is not None and code not in (0, 30):
            flags.append(f"실패({code})")
        elif f_code is not None:
            flags.append(f"실패({f_code}, {f_count if f_count is not None else '?'}회)")
        if _vkey(cur) is None:
            flags.append("버전 형식 오류")
        if r.get("manual"):
            flags.append("수동 조치")
        if r.get("paused"):
            flags.append("일시 정지")
        cv = chan.get(app, {}).get("version") if chan else _s(r.get("channel_version"), 40) or None
        if cv and _vkey(cur) and _vkey(cv) and _vkey(cur) < _vkey(cv):
            flags.append("뒤처짐")
        running = [_s(v, 40) for v in (r.get("running") or [])[:MAX_RUNNING] if isinstance(v, str)]
        if any(v != cur for v in running):
            flags.append("재시작 대기")
        rows.append({"file": _s(p.name), "computer": _s(r.get("computer"), 60), "app_id": app, "current": cur,
                     "channel_version": cv, "last_check": _s(r.get("last_check"), 40),
                     "last_result": {"code": code, "message": _s(last.get("message"), 300)},
                     "failing": {"code": f_code, "count": f_count, "message": _s(failing.get("message"), 300)} if failing else None,
                     "manual": _s(r.get("manual"), 300) or None, "running": running, "report_age_hours": round(age_h, 1),
                     "flags": flags})
    rows.sort(key=lambda x: (x["app_id"], x["computer"]))
    return {"reports": str(reports), "channel": str(channel) if channel else None, "count": len(rows),
            "ok": sum(1 for x in rows if not x["flags"]), "rows": rows, "bad_files": bad, "warnings": warnings}
