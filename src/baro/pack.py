"""`baro pack`: 서명된 번들 → 업데이트 패키지(zip).

zip 구조 = 번들 폴더 그대로(manifest.json, manifest.sig + 매니페스트의 모든 파일).
장비 쪽 baro-apply.ps1이 서명 → 항목 → 해시 순으로 검증한다.
같은 번들이면 같은 zip이 나오도록 항목 순서와 시각을 고정한다.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

from . import manifest, signing, trust
from .errors import BaroError
from .util import sha256_file

_FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def pack(bundle: Path, out_dir: Path | None = None, pubkey: Path | None = None,
         trust_file: Path | None = None) -> dict:
    bundle = bundle.resolve()
    mpath, spath = bundle / "manifest.json", bundle / "manifest.sig"
    if not mpath.exists():
        raise BaroError("verify", f"manifest.json이 없습니다: {bundle}", hint="`baro build`로 만든 번들 폴더를 지정하세요.")
    if not spath.exists():
        raise BaroError("signature", "서명되지 않은 번들은 패키지로 만들 수 없습니다(장비가 거부함).",
                        hint="`baro build --sign-key <개인키>`로 다시 빌드하세요.")
    mbytes = mpath.read_bytes()
    if pubkey and not signing.verify(mbytes, spath.read_text(encoding="ascii"), pubkey):
        raise BaroError("signature", "manifest.sig가 주어진 공개키와 맞지 않습니다.")
    v = manifest.verify_bundle(bundle)
    if not v["ok"]:
        raise BaroError("verify", "번들이 매니페스트와 다릅니다(빌드 후 수정됨).",
                        detail=json.dumps({k: v[k][:10] for k in ("missing", "changed", "extra")}, ensure_ascii=False))
    m = json.loads(mbytes)
    stmt = None
    if trust_file:
        stmt = trust.read_statement(trust_file)   # 자체 서명 확인. 장비가 그 서명 키를 믿는지는 장비가 판단
        if stmt["app_id"] not in ("*", m["app_id"]):
            raise BaroError("usage", f"다른 앱용 신뢰 키 변경 문서입니다(문서: {stmt['app_id']}, 번들: {m['app_id']}).")
    out_dir = (out_dir or bundle.parent).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    zpath = out_dir / f"{m['app_id']}-{m['version']}.zip"
    tmp = zpath.with_suffix(".zip.part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name in ["manifest.json", "manifest.sig", *sorted(m["files"])]:
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            with open(bundle / name, "rb") as src, z.open(info, "w") as dst:
                while chunk := src.read(1 << 20):
                    dst.write(chunk)
        if trust_file:   # 매니페스트 밖의 자체 서명 문서. 장비가 apply 때 먼저 적용한다
            info = zipfile.ZipInfo(trust.ENTRY_NAME, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, trust_file.read_bytes())
    tmp.replace(zpath)
    digest = sha256_file(zpath)
    (out_dir / f"{zpath.name}.sha256").write_text(f"{digest}  {zpath.name}\n", encoding="ascii")
    return {"package": str(zpath), "sha256": digest, "app_id": m["app_id"], "version": m["version"],
            "files": len(m["files"]), "size_mb": round(zpath.stat().st_size / 2**20, 1),
            "trust": ({k: stmt[k] for k in ("signer", "seq", "app_id")} | {"add": [a["id"] for a in stmt["add"]],
                                                                          "revoke": stmt["revoke"]}) if stmt else None}
