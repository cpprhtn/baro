"""구조화 오류와 종료 코드.

종료 코드는 플랜트 절차·AI 루프가 분기할 수 있게 고정한다.
"""
from __future__ import annotations

EXIT_CODES = {
    "ok": 0,
    "usage": 1,
    "config": 2,      # pyproject.toml [tool.baro] 문제
    "lock": 3,        # uv.lock 없음·오래됨
    "runtime": 4,     # 런타임 다운로드·서명 검증 실패
    "install": 5,     # 의존성 설치 실패
    "deps": 6,        # 번들 밖 DLL 의존(엄격 모드에서만 오류)
    "smoke": 7,       # 진입 모듈 import 실패
    "verify": 10,     # 매니페스트 해시 불일치
    "signature": 11,  # 서명 검증 실패
    "io": 20,
}


class BaroError(Exception):
    """사람과 기계가 모두 읽을 수 있는 오류. hint에는 고치는 방법을 적는다."""

    def __init__(self, kind: str, message: str, hint: str | None = None, detail: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint
        self.detail = detail

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.kind, 1)

    def to_dict(self) -> dict:
        d = {"error": self.kind, "exit_code": self.exit_code, "message": self.message}
        if self.hint:
            d["hint"] = self.hint
        if self.detail:
            d["detail"] = self.detail
        return d
