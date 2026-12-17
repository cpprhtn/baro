"""업데이트 서명: ECDSA P-256 / SHA-256, 서명은 IEEE P1363(r||s 64바이트) base64.

Windows CNG(ECDsaCng)로 검증할 수 있는 형식이다(Ed25519는 CNG 미지원이라 쓰지 않음).
공개키는 PEM과 CNG용 BCRYPT_ECCKEY_BLOB(base64) 두 형식으로 내보낸다.
릴리스 서명 키는 사람이 보관한다. 이 모듈은 키 파일을 만들 뿐 보관하지 않는다.
"""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

from .errors import BaroError


PASSWORD_ENV = "BARO_KEY_PASSWORD"   # 자동화용. 대화형이면 프롬프트로 묻는다


def _ask_password(prompt: str, confirm: bool = False) -> bytes:
    import getpass
    import os
    import sys
    env = os.environ.get(PASSWORD_ENV)
    if env:
        return env.encode("utf-8")
    if not sys.stdin or not sys.stdin.isatty():
        raise BaroError("signature", "개인키 암호가 필요한데 입력받을 수 없습니다(대화형 터미널 아님).",
                        hint=f"환경변수 {PASSWORD_ENV}로 주거나 터미널에서 실행하세요.")
    pw = getpass.getpass(prompt)
    if confirm and getpass.getpass("암호 확인: ") != pw:
        raise BaroError("usage", "두 암호가 다릅니다.")
    if not pw:
        raise BaroError("usage", "빈 암호는 쓸 수 없습니다.")
    return pw.encode("utf-8")


def keygen(out_dir: Path, name: str = "baro-release", *, password: bool = False) -> dict:
    """password=True면 개인키 PEM을 암호로 보호(PKCS#8, 최선의 알고리즘). 서명할 때 암호를 묻는다."""
    out_dir.mkdir(parents=True, exist_ok=True)
    priv_path = out_dir / f"{name}.key.pem"
    if priv_path.exists():
        raise BaroError("io", f"키 파일이 이미 있습니다: {priv_path}", hint="덮어쓰지 않습니다. 다른 --name을 쓰세요.")
    enc = (serialization.BestAvailableEncryption(_ask_password("개인키 암호: ", confirm=True)) if password
           else serialization.NoEncryption())
    key = ec.generate_private_key(ec.SECP256R1())
    priv_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, enc))
    pub = key.public_key()
    pub_pem = out_dir / f"{name}.pub.pem"
    pub_pem.write_bytes(pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    pub_blob = out_dir / f"{name}.pub.eccblob.b64"
    blob = cng_blob_from_pem(pub_pem)
    pub_blob.write_text(blob, encoding="ascii")
    return {"private_key": str(priv_path), "public_pem": str(pub_pem), "public_cng_blob": str(pub_blob),
            "key_id": key_id(blob), "encrypted": password}


def key_id(blob_b64: str) -> str:
    """키 ID = CNG blob(72바이트) sha256 앞 16자. 장비 쪽 baro-apply.ps1과 같은 규칙."""
    return hashlib.sha256(base64.b64decode(blob_b64.strip())).hexdigest()[:16]


def public_key_of(key_path: Path) -> str:
    """개인키 PEM → 공개키 CNG blob base64."""
    n = _load_private(key_path).public_key().public_numbers()
    blob = b"ECS1" + (32).to_bytes(4, "little") + n.x.to_bytes(32, "big") + n.y.to_bytes(32, "big")
    return base64.b64encode(blob).decode("ascii")


def verify_blob(data: bytes, sig_b64: str, blob_b64: str) -> bool:
    """CNG blob 형식 공개키로 검증(신뢰 키 변경 문서·채널 인덱스용). 형식이 깨진 서명·키도 예외 대신 False."""
    try:
        raw = base64.b64decode(blob_b64.strip(), validate=True)
        sig = base64.b64decode(sig_b64.strip(), validate=True)
        if len(raw) != 72 or raw[:4] != b"ECS1" or len(sig) != 64:
            return False
        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(raw[8:40], "big"), int.from_bytes(raw[40:72], "big"),
                                            ec.SECP256R1()).public_key()
        pub.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                   data, ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError, AttributeError):
        return False


def cng_blob_from_pem(pub_pem: Path) -> str:
    """공개키 PEM → PowerShell(CngKey.Import)용 BCRYPT_ECCKEY_BLOB base64."""
    pub = serialization.load_pem_public_key(pub_pem.read_bytes())
    if not isinstance(pub, ec.EllipticCurvePublicKey) or pub.curve.name != "secp256r1":
        raise BaroError("signature", "공개키는 ECDSA P-256이어야 합니다.", hint="`baro keygen`이 만든 .pub.pem을 쓰세요.")
    n = pub.public_numbers()
    blob = b"ECS1" + (32).to_bytes(4, "little") + n.x.to_bytes(32, "big") + n.y.to_bytes(32, "big")
    return base64.b64encode(blob).decode("ascii")


_KEY_CACHE: dict[str, ec.EllipticCurvePrivateKey] = {}   # 한 명령 안에서 암호를 한 번만 묻는다


def _load_private(path: Path) -> ec.EllipticCurvePrivateKey:
    cache_key = str(Path(path).resolve())
    if cache_key in _KEY_CACHE:
        return _KEY_CACHE[cache_key]
    data = path.read_bytes() if path.exists() else None
    if data is None:
        raise BaroError("signature", f"서명 키를 읽을 수 없습니다: {path}", detail="파일 없음")
    try:
        if b"ENCRYPTED" in data:
            key = serialization.load_pem_private_key(data, password=_ask_password(f"개인키 암호({path.name}): "))
        else:
            key = serialization.load_pem_private_key(data, password=None)
    except BaroError:
        raise
    except ValueError as e:
        raise BaroError("signature", f"서명 키를 읽을 수 없습니다(암호가 틀렸거나 손상): {path}", detail=str(e)) from e
    except Exception as e:
        raise BaroError("signature", f"서명 키를 읽을 수 없습니다: {path}", detail=str(e)) from e
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise BaroError("signature", "서명 키는 ECDSA P-256이어야 합니다.", hint="`baro keygen`으로 만드세요.")
    _KEY_CACHE[cache_key] = key
    return key


def sign(data: bytes, key_path: Path) -> str:
    key = _load_private(key_path)
    r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
    return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode("ascii")


def verify(data: bytes, sig_b64: str, pub_pem: Path) -> bool:
    pub = serialization.load_pem_public_key(pub_pem.read_bytes())
    try:
        raw = base64.b64decode(sig_b64.strip(), validate=True)
    except ValueError:      # 깨진 manifest.sig: traceback 대신 '서명 불일치'
        return False
    if len(raw) != 64:
        return False
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        pub.verify(der, data, ec.ECDSA(hashes.SHA256()))  # type: ignore[union-attr]
        return True
    except InvalidSignature:
        return False
