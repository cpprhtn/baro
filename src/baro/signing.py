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


def keygen(out_dir: Path, name: str = "baro-release") -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    priv_path = out_dir / f"{name}.key.pem"
    if priv_path.exists():
        raise BaroError("io", f"키 파일이 이미 있습니다: {priv_path}", hint="덮어쓰지 않습니다. 다른 --name을 쓰세요.")
    key = ec.generate_private_key(ec.SECP256R1())
    priv_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    pub = key.public_key()
    pub_pem = out_dir / f"{name}.pub.pem"
    pub_pem.write_bytes(pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    pub_blob = out_dir / f"{name}.pub.eccblob.b64"
    blob = cng_blob_from_pem(pub_pem)
    pub_blob.write_text(blob, encoding="ascii")
    return {"private_key": str(priv_path), "public_pem": str(pub_pem), "public_cng_blob": str(pub_blob),
            "key_id": key_id(blob)}


def key_id(blob_b64: str) -> str:
    """키 ID = CNG blob(72바이트) sha256 앞 16자. 장비 쪽 baro-apply.ps1과 같은 규칙."""
    return hashlib.sha256(base64.b64decode(blob_b64.strip())).hexdigest()[:16]


def public_key_of(key_path: Path) -> str:
    """개인키 PEM → 공개키 CNG blob base64."""
    n = _load_private(key_path).public_key().public_numbers()
    blob = b"ECS1" + (32).to_bytes(4, "little") + n.x.to_bytes(32, "big") + n.y.to_bytes(32, "big")
    return base64.b64encode(blob).decode("ascii")


def verify_blob(data: bytes, sig_b64: str, blob_b64: str) -> bool:
    """CNG blob 형식 공개키로 검증(신뢰 키 변경 문서용)."""
    raw = base64.b64decode(blob_b64.strip())
    if len(raw) != 72 or raw[:4] != b"ECS1":
        return False
    pub = ec.EllipticCurvePublicNumbers(int.from_bytes(raw[8:40], "big"), int.from_bytes(raw[40:72], "big"),
                                        ec.SECP256R1()).public_key()
    sig = base64.b64decode(sig_b64.strip())
    if len(sig) != 64:
        return False
    try:
        pub.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                   data, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


def cng_blob_from_pem(pub_pem: Path) -> str:
    """공개키 PEM → PowerShell(CngKey.Import)용 BCRYPT_ECCKEY_BLOB base64."""
    pub = serialization.load_pem_public_key(pub_pem.read_bytes())
    if not isinstance(pub, ec.EllipticCurvePublicKey) or pub.curve.name != "secp256r1":
        raise BaroError("signature", "공개키는 ECDSA P-256이어야 합니다.", hint="`baro keygen`이 만든 .pub.pem을 쓰세요.")
    n = pub.public_numbers()
    blob = b"ECS1" + (32).to_bytes(4, "little") + n.x.to_bytes(32, "big") + n.y.to_bytes(32, "big")
    return base64.b64encode(blob).decode("ascii")


def _load_private(path: Path) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except Exception as e:
        raise BaroError("signature", f"서명 키를 읽을 수 없습니다: {path}", detail=str(e)) from e
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise BaroError("signature", "서명 키는 ECDSA P-256이어야 합니다.", hint="`baro keygen`으로 만드세요.")
    return key


def sign(data: bytes, key_path: Path) -> str:
    key = _load_private(key_path)
    r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
    return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode("ascii")


def verify(data: bytes, sig_b64: str, pub_pem: Path) -> bool:
    pub = serialization.load_pem_public_key(pub_pem.read_bytes())
    raw = base64.b64decode(sig_b64.strip())
    if len(raw) != 64:
        return False
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        pub.verify(der, data, ec.ECDSA(hashes.SHA256()))  # type: ignore[union-attr]
        return True
    except InvalidSignature:
        return False
