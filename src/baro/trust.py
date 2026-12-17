"""신뢰 키 변경 문서(`baro trust`): 장비가 믿는 업데이트 서명 키를 추가·폐기한다.

장비는 지금 믿는 키로 서명된 문서만 받아들인다. 그래서 키를 바꿀 때는
  1) 새 키를 만들고(`baro keygen`)
  2) 지금 키로 "새 키 추가" 문서에 서명해 장비에 적용한 뒤(`baro-apply trust`, 또는 `baro pack --trust`로 패키지에 넣어 apply 때 함께)
  3) 새 키로 서명한 패키지를 배포하고
  4) 필요하면 "옛 키 폐기" 문서를 낸다(새 키로 서명).
유출 대응: 남은 키(예: 처음부터 키트에 넣어 둔 오프라인 예비 키)로 "유출된 키 폐기 + 새 키 추가"에 서명한다.

문서 형식(envelope): {"type": "baro-trust", "payload": base64(문장 JSON), "key_id": 서명 키 ID,
"signer_key": 서명 키 공개 blob, "signature": base64(P1363)}. 장비는 signer_key가 아니라 자기 신뢰 목록으로 검증한다
(signer_key는 사람이 내용을 확인하고 pack이 미리 검증하기 위한 것).
장비 규칙: seq는 장비에 적용된 값보다 커야 한다(재전송 방지), 폐기한 키는 다시 추가 불가, 모든 키 폐기 불가.
"""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path

from . import signing
from .errors import BaroError

ENTRY_NAME = "baro-trust.json"   # 업데이트 패키지 안에서의 이름


def _blob_from(path_or_id: str) -> str | None:
    p = Path(path_or_id)
    if p.suffix == ".pem" and p.exists():
        return signing.cng_blob_from_pem(p)
    if p.exists() and p.name.endswith(".b64"):
        return p.read_text(encoding="ascii").strip()
    return None


def make_statement(sign_key: Path, out: Path, *, add: list[Path] = (), revoke: list[str] = (),
                   app_id: str = "*", seq: int | None = None, note: str = "") -> dict:
    if not add and not revoke:
        raise BaroError("usage", "추가(--add)나 폐기(--revoke)할 키가 하나는 있어야 합니다.")
    if out.exists():
        raise BaroError("io", f"출력 파일이 이미 있습니다: {out}", hint="덮어쓰지 않습니다.")
    signer_blob = signing.public_key_of(sign_key)
    signer_id = signing.key_id(signer_blob)
    adds = []
    for p in add:
        blob = _blob_from(str(p))
        if not blob:
            raise BaroError("usage", f"추가할 공개키를 읽을 수 없습니다: {p}", hint="`baro keygen`이 만든 .pub.pem을 지정하세요.")
        if signing.key_id(blob) not in {a["id"] for a in adds}:   # 같은 키를 두 번 지정해도 한 번만
            adds.append({"id": signing.key_id(blob), "key": blob})
    revokes = []
    for r in revoke:
        blob = _blob_from(r)
        rid = signing.key_id(blob) if blob else r.strip().lower()
        if len(rid) != 16 or any(c not in "0123456789abcdef" for c in rid):
            raise BaroError("usage", f"폐기할 키는 .pub.pem 경로나 16자리 키 ID여야 합니다: {r}")
        revokes.append(rid)
    if {a["id"] for a in adds} & set(revokes):
        raise BaroError("usage", "같은 키를 추가와 폐기에 동시에 지정했습니다.")
    seq = int(seq if seq is not None else time.time())
    if seq <= 0:
        raise BaroError("usage", f"seq는 양수여야 합니다: {seq}")
    revokes = list(dict.fromkeys(revokes))
    stmt = {"schema_version": 1, "type": "baro-trust", "app_id": app_id,
            "seq": seq,
            "add": adds, "revoke": revokes, "note": note,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    payload = json.dumps(stmt, indent=1, sort_keys=True, ensure_ascii=False).encode("utf-8")
    env = {"type": "baro-trust", "key_id": signer_id, "signer_key": signer_blob,
           "payload": base64.b64encode(payload).decode("ascii"),
           "signature": signing.sign(payload, sign_key)}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(env, indent=1) + "\n", encoding="utf-8")
    return {"file": str(out), "signer": signer_id, "seq": stmt["seq"], "app_id": app_id,
            "add": [a["id"] for a in adds], "revoke": revokes}


def read_statement(path: Path) -> dict:
    """문서를 읽고 자체 서명(signer_key)이 맞는지 확인한다. 장비의 신뢰 여부는 장비가 판단한다."""
    try:
        env = json.loads(path.read_text(encoding="utf-8"))
        payload = base64.b64decode(env["payload"])
        stmt = json.loads(payload)
    except Exception as e:
        raise BaroError("signature", f"신뢰 키 변경 문서를 읽을 수 없습니다: {path}", detail=str(e)) from e
    if env.get("type") != "baro-trust" or stmt.get("type") != "baro-trust":
        raise BaroError("signature", f"신뢰 키 변경 문서가 아닙니다: {path}")
    if signing.key_id(env["signer_key"]) != env.get("key_id") or not signing.verify_blob(payload, env["signature"], env["signer_key"]):
        raise BaroError("signature", f"신뢰 키 변경 문서의 서명이 맞지 않습니다: {path}")
    return {"signer": env["key_id"], **stmt}
