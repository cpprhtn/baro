"""`baro publish`: 업데이트 패키지를 채널 폴더(사내 공유 등)에 올리고 서명된 채널 인덱스를 쓴다.

장비의 자동 업데이트(`baro-apply update run`)는 채널 폴더의 zip을 직접 고르지 않고 인덱스에 이름이 오른 버전만 받는다.
  - 공유에 쓸 수 있는 사람이 철회한 옛 서명 패키지를 다시 올려도, 인덱스가 가리키지 않으면 배포되지 않는다.
  - 인덱스의 seq는 단조 증가하고 장비는 본 적 있는 seq보다 낮은 인덱스를 무시한다(재전송 방지).
  - 패키지를 먼저 .part로 복사해 이름을 바꾼 뒤 인덱스를 쓴다(복사 중인 파일을 장비가 집지 않는다).
인덱스 형식(envelope)은 신뢰 키 변경 문서와 같다: {"type", "payload": base64(JSON), "key_id", "signer_key", "signature"}.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

from . import signing
from .errors import BaroError
from .util import sha256_file

CHANNEL_TYPE = "baro-channel"
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.zip$")


def index_path(channel: Path, app_id: str) -> Path:
    return channel / f"{app_id}.channel.json"


def channel_name(channel: Path) -> str:
    """서명된 인덱스에 넣는 채널 이름 = 채널 폴더 이름. 장비는 자기 채널 폴더 이름과 비교한다
    (공유에 쓸 수 있는 사람이 pilot 인덱스를 all 폴더로 복사해 운영 PC 전체에 내보내지 못하게)."""
    name = Path(os.path.abspath(channel)).name
    if not name:
        raise BaroError("usage", f"채널은 공유 안의 폴더여야 합니다(공유나 드라이브 최상위 불가): {channel}",
                        hint=r"예: \\nas\baro\my-app\all")
    return name


def read_index(path: Path, trusted_pubkeys: list[Path] | None = None) -> dict:
    """인덱스를 읽고 서명을 확인한다. trusted_pubkeys가 없으면 인덱스에 든 signer_key로만 확인한다
    (형식 확인용; 공유에 쓸 수 있는 사람이 자기 키로 만든 인덱스도 통과한다). 장비는 자기 신뢰 키로 확인한다."""
    try:
        env = json.loads(path.read_text(encoding="utf-8"))
        payload = base64.b64decode(env["payload"], validate=True)
        idx = json.loads(payload)
    except Exception as e:
        raise BaroError("signature", f"채널 인덱스를 읽을 수 없습니다: {path}", detail=str(e)) from e
    if env.get("type") != CHANNEL_TYPE or idx.get("type") != CHANNEL_TYPE:
        raise BaroError("signature", f"채널 인덱스가 아닙니다: {path}")
    if trusted_pubkeys:
        blobs = {signing.key_id(b): b for b in (signing.cng_blob_from_pem(p) for p in trusted_pubkeys)}
        blob = blobs.get(env.get("key_id"))
        if not blob or not signing.verify_blob(payload, env["signature"], blob):
            raise BaroError("signature", f"채널 인덱스가 지정한 공개키로 서명되지 않았습니다: {path}")
    elif signing.key_id(env["signer_key"]) != env.get("key_id") or not signing.verify_blob(payload, env["signature"], env["signer_key"]):
        raise BaroError("signature", f"채널 인덱스의 서명이 맞지 않습니다: {path}")
    return {"signer": env["key_id"], **idx}


def _package_info(package: Path, signer_blob: str) -> dict:
    try:
        with zipfile.ZipFile(package) as z:
            m_bytes = z.read("manifest.json")
            sig = z.read("manifest.sig").decode("ascii")
    except (KeyError, zipfile.BadZipFile, OSError) as e:
        raise BaroError("usage", f"baro pack이 만든 업데이트 패키지가 아닙니다: {package}", detail=str(e)) from e
    if not signing.verify_blob(m_bytes, sig, signer_blob):
        raise BaroError("signature", "패키지가 이 서명 키로 서명되지 않았습니다.",
                        hint="패키지를 만든(baro build --sign-key) 키와 같은 키로 publish하세요. 장비는 둘 다 신뢰 키로 확인합니다.")
    m = json.loads(m_bytes)
    return {"app_id": m["app_id"], "version": m["version"]}


def publish(package: Path, channel: Path, sign_key: Path, *, seq: int | None = None) -> dict:
    package = package.resolve()
    if not package.is_file():
        raise BaroError("usage", f"패키지가 없습니다: {package}")
    if not _FILE.match(package.name):
        raise BaroError("usage", f"패키지 파일 이름에 쓸 수 없는 문자가 있습니다: {package.name}")
    signer_blob = signing.public_key_of(sign_key)
    info = _package_info(package, signer_blob)
    chan = channel_name(channel)
    channel.mkdir(parents=True, exist_ok=True)
    idx_path = index_path(channel, info["app_id"])
    seq = int(seq if seq is not None else time.time())
    if seq <= 0:
        raise BaroError("usage", f"seq는 양수여야 합니다: {seq}")
    prev = None
    if idx_path.exists():
        try:
            prev = read_index(idx_path)
        except BaroError as e:
            # 깨진 인덱스를 덮어쓰면, 그 전에 더 큰 seq가 있었을 때 장비가 새 인덱스를 '낮은 seq'로 무시한다
            raise BaroError("usage", f"채널의 기존 인덱스를 읽을 수 없어 덮어쓰지 않았습니다: {idx_path}", detail=e.message,
                            hint="누가 바꿨는지 확인하세요. 장비가 본 seq보다 큰 값을 --seq로 주고, 그 파일을 지운 뒤 다시 publish하세요.") from e
        if seq <= int(prev.get("seq", 0)):
            raise BaroError("usage", f"seq({seq})가 채널의 현재 seq({prev['seq']})보다 커야 합니다.",
                            hint="--seq를 지정하지 않으면 현재 시각을 씁니다. 시계가 뒤로 갔다면 --seq로 더 큰 값을 주세요.")

    sha = sha256_file(package)
    size = package.stat().st_size
    dest = channel / package.name
    if not (dest.exists() and dest.stat().st_size == size and sha256_file(dest) == sha):
        part = dest.with_name(dest.name + ".part")
        shutil.copyfile(package, part)
        if sha256_file(part) != sha:
            part.unlink(missing_ok=True)
            raise BaroError("io", f"채널 폴더로 복사한 파일의 해시가 다릅니다: {dest}")
        os.replace(part, dest)

    idx = {"schema_version": 1, "type": CHANNEL_TYPE, "app_id": info["app_id"], "channel": chan, "version": info["version"],
           "file": package.name, "sha256": sha, "size": size, "seq": seq,
           "issued": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    payload = json.dumps(idx, indent=1, sort_keys=True).encode("utf-8")
    env = {"type": CHANNEL_TYPE, "key_id": signing.key_id(signer_blob), "signer_key": signer_blob,
           "payload": base64.b64encode(payload).decode("ascii"), "signature": signing.sign(payload, sign_key)}
    part = idx_path.with_name(idx_path.name + ".part")
    part.write_text(json.dumps(env, indent=1) + "\n", encoding="utf-8")
    os.replace(part, idx_path)
    return {"channel": str(channel), "index": str(idx_path), "package": str(dest), "app_id": info["app_id"],
            "version": info["version"], "seq": seq, "sha256": sha, "size": size,
            "previous": {"version": prev["version"], "seq": prev["seq"]} if prev else None}
