"""python.org Windows embeddable 런타임 준비.

python.org embeddable은 PE 파일 전부가 PSF·Microsoft 서명이고, python-build-standalone은
python.exe가 미서명이었다. 그래서 기본 런타임은 python.org embeddable이고, 서명을 검증한다.
"""
from __future__ import annotations

import os
import re
import shutil
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from . import authenticode
from .errors import BaroError
from .util import is_pe, sha256_file

EMBED_URL = "https://www.python.org/ftp/python/{v}/python-{v}-embed-amd64.zip"
FULL_URL = "https://www.python.org/ftp/python/{v}/python-{v}-amd64.zip"
TRUSTED_RUNTIME_SIGNERS = {"Python Software Foundation", "Microsoft Windows", "Microsoft Corporation"}
# 3.13.x embeddable의 vcruntime140*.dll은 이 Microsoft 인증서로 서명돼 있다. 이 인증서는 제3자 구성요소에도
# 쓰이므로 VC++ 런타임 파일 이름에만 허용한다.
VC_RUNTIME_EXTRA_SIGNERS = {"Microsoft Windows Software Compatibility Publisher"}


def _trusted(name: str, signer: str) -> bool:
    if signer in TRUSTED_RUNTIME_SIGNERS:
        return True
    n = name.lower()
    return signer in VC_RUNTIME_EXTRA_SIGNERS and n.startswith(("vcruntime140", "msvcp140")) and n.endswith(".dll")


def cache_dir() -> Path:
    base = os.environ.get("BARO_CACHE") or os.path.join(os.environ.get("LOCALAPPDATA", str(Path.home())), "baro", "cache")
    p = Path(base)
    p.mkdir(parents=True, exist_ok=True)
    return p


def fetch_embed(version: str, local_zip: Path | None = None) -> Path:
    """embeddable zip 경로를 돌려준다. local_zip이 있으면 네트워크를 쓰지 않는다."""
    if local_zip:
        if not local_zip.exists():
            raise BaroError("runtime", f"지정한 런타임 zip이 없습니다: {local_zip}")
        return local_zip
    dst = cache_dir() / f"python-{version}-embed-amd64.zip"
    if dst.exists():
        return dst
    url = EMBED_URL.format(v=version)
    tmp = dst.with_suffix(".part")
    try:
        with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise BaroError("runtime", f"런타임 다운로드 실패: {url}",
                        hint="버전이 python.org에 있는지 확인하거나, 오프라인이면 --python-zip으로 미리 받은 파일을 지정하세요.",
                        detail=str(e)) from e
    tmp.replace(dst)
    return dst


_API_RELEASE = "https://www.python.org/api/v2/downloads/release/?name=Python%20{v}"
_API_FILES = "https://www.python.org/api/v2/downloads/release_file/?release={id}"
_WIN_INDEX = "https://www.python.org/ftp/python/index-windows.json"   # Python 설치 관리자 색인(정식 배포 zip 해시)


def _get_json(url: str, timeout: float = 15):
    import json
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def official_sha256(url: str, version: str) -> str | None:
    """python.org가 공개한 그 파일의 SHA-256. 못 찾거나 오프라인이면 None."""
    try:
        rel = _get_json(_API_RELEASE.format(v=version))
        if rel:
            rid = rel[0]["resource_uri"].rstrip("/").split("/")[-1]
            for f in _get_json(_API_FILES.format(id=rid)):
                if f.get("url") == url and f.get("sha256_sum"):
                    return f["sha256_sum"].lower()
        page, n = _WIN_INDEX, 0
        while page and n < 20:
            idx = _get_json(page)
            for v in idx.get("versions", []):
                if v.get("url") == url and (v.get("hash") or {}).get("sha256"):
                    return v["hash"]["sha256"].lower()
            nxt = idx.get("next")
            page = urllib.parse.urljoin(page, nxt) if nxt else None
            n += 1
    except Exception:
        return None
    return None


def verify_official(path: Path, url: str, version: str) -> dict:
    """받은(또는 캐시된·지정한) zip을 python.org 공개 해시와 대조. 다르면 오류, 확인 못 하면 unverified."""
    actual = sha256_file(path)
    expected = official_sha256(url, version)
    if expected is None:
        return {"file": path.name, "sha256": actual, "official": None, "status": "unverified"}
    if actual != expected:
        raise BaroError("runtime", f"{path.name}의 SHA-256이 python.org 공개 값과 다릅니다.",
                        hint="캐시나 지정한 파일이 손상·변조됐을 수 있습니다. 캐시 파일을 지우고 다시 빌드하세요: " + str(path),
                        detail=f"받은 값:   {actual}\npython.org: {expected}")
    return {"file": path.name, "sha256": actual, "official": expected, "status": "ok"}


def fetch_full(version: str, local_zip: Path | None = None) -> Path:
    """python.org 정식 배포 zip(설치 관리자가 쓰는 것). embeddable에 없는 tkinter를 여기서 가져온다."""
    if local_zip:
        if not local_zip.exists():
            raise BaroError("runtime", f"지정한 정식 배포 zip이 없습니다: {local_zip}")
        return local_zip
    dst = cache_dir() / f"python-{version}-amd64.zip"
    if dst.exists():
        return dst
    url = FULL_URL.format(v=version)
    tmp = dst.with_suffix(".part")
    try:
        with urllib.request.urlopen(url, timeout=300) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise BaroError("runtime", f"tkinter용 정식 배포 zip 다운로드 실패: {url}",
                        hint="오프라인이면 같은 주소의 zip을 미리 받아 --python-full-zip으로 지정하세요. "
                             "tkinter가 필요 없으면 [tool.baro] tkinter = false.",
                        detail=str(e)) from e
    tmp.replace(dst)
    return dst


_TK_DLL = re.compile(r"^(_tkinter\.pyd|tcl\d+t?\.dll|tk\d+t?\.dll|tcl\d+tk\d+\.dll|zlib1\.dll)$", re.I)
# Tcl/Tk 8.6(3.13 이하)의 tcl/에는 실행에 필요 없는 빌드 도구(nmake, 서명 없는 nmakehlp.exe)·링크용 .lib·
# 데모, 3.13에서 제거된 tix가 섞여 있다. 3.14(Tcl/Tk 9)는 스크립트가 DLL 안에 들어 있어 tcl/이 없다.
_TK_SKIP = re.compile(r"^tcl/(nmake/|tix|tk[\d.]+/demos/)|\.(lib|sh)$", re.I)


def add_tkinter(full_zip: Path, runtime_dir: Path, *, allow_unsigned: bool = False) -> dict:
    """정식 배포 zip의 tkinter(_tkinter.pyd, Tcl/Tk DLL, Lib/tkinter, tcl/)를 embeddable 런타임에 넣는다.

    런타임 폴더는 ._pth의 '.'이라 tkinter 패키지가 import되고, _tkinter는 sys.prefix\\tcl에서 Tcl 라이브러리를 찾는다.
    """
    copied: list[Path] = []
    with zipfile.ZipFile(full_zip) as z:
        names = z.namelist()
        if not any(n.lower() == "dlls/_tkinter.pyd" for n in names):
            raise BaroError("runtime", f"정식 배포 zip에 tkinter가 없습니다: {full_zip.name}")
        for n in names:
            if n.endswith("/"):
                continue
            if n.startswith("DLLs/") and _TK_DLL.match(n[5:]):
                rel = n[5:]
            elif n.startswith("Lib/tkinter/") and "/test" not in n:
                rel = n[4:]
            elif n.startswith("tcl/") and not _TK_SKIP.search(n):
                rel = n
            else:
                continue
            dst = runtime_dir / rel
            if dst.exists():          # embeddable에 이미 있는 파일(예: zlib1.dll)은 그대로 둔다
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(z.read(n))
            copied.append(dst)
    pes = [p for p in copied if is_pe(p)]
    sigs = authenticode.check(pes)
    bad = {p.name: f"{s.status} {s.signer}".strip() for p, s in sigs.items() if not (s.valid and _trusted(p.name, s.signer))}
    if bad and not allow_unsigned:
        raise BaroError("runtime", f"tkinter 바이너리 {len(bad)}개의 서명이 신뢰 목록과 다릅니다.",
                        hint="python.org 공식 정식 배포 zip을 쓰세요.",
                        detail="\n".join(f"{k}: {v}" for k, v in bad.items()))
    return {"zip": str(full_zip), "zip_sha256": sha256_file(full_zip), "files": len(copied),
            "pe_files": len(pes), "size_mb": round(sum(p.stat().st_size for p in copied) / 2**20, 1),
            "tcl_version": next((p.stem for p in pes if p.name.lower().startswith("tcl")), "")}


def write_pth(runtime_dir: Path, python_tag: str, extra_site_paths: list[str] = ()) -> None:
    """sys.path를 명시적으로 고정한다.

    'import site'는 넣지 않는다: 넣으면 격리 모드인데도 사용자 site(%APPDATA%\\Python\\...)가 켜지고
    그 안의 .pth 코드가 실행된다. 의존성 .pth의 경로 줄은 extra_site_paths(site-packages 기준)로 받는다.
    """
    lines = [f"python{python_tag}.zip", ".", "..\\site-packages", "..\\app"]
    lines += ["..\\site-packages\\" + p.replace("/", "\\") for p in extra_site_paths]
    (runtime_dir / f"python{python_tag}._pth").write_text("\n".join(lines) + "\n", encoding="utf-8")


def install_runtime(embed_zip: Path, runtime_dir: Path, python_tag: str, *, allow_unsigned: bool = False) -> dict:
    with zipfile.ZipFile(embed_zip) as z:
        z.extractall(runtime_dir)
    pth = runtime_dir / f"python{python_tag}._pth"
    if not pth.exists():
        raise BaroError("runtime", f"embeddable 런타임에 {pth.name}이 없습니다.",
                        hint="[tool.baro] python 버전과 런타임 zip 버전이 같은지 확인하세요.")
    write_pth(runtime_dir, python_tag)

    pes = [p for p in runtime_dir.rglob("*") if p.is_file() and is_pe(p)]
    sigs = authenticode.check(pes)
    bad = {str(p.relative_to(runtime_dir)): f"{s.status} {s.signer}".strip()
           for p, s in sigs.items() if not (s.valid and _trusted(p.name, s.signer))}
    if bad and not allow_unsigned:
        raise BaroError("runtime", f"런타임 바이너리 {len(bad)}개의 서명이 신뢰 목록과 다릅니다.",
                        hint="python.org 공식 embeddable zip을 쓰세요. 의도한 것이면 --allow-unsigned-runtime.",
                        detail="\n".join(f"{k}: {v}" for k, v in list(bad.items())[:20]))
    signers: dict[str, int] = {}
    for s in sigs.values():
        if s.valid:
            signers[s.signer] = signers.get(s.signer, 0) + 1
    return {"zip": str(embed_zip), "zip_sha256": sha256_file(embed_zip), "pe_files": len(pes),
            "signed_valid": sum(s.valid for s in sigs.values()), "signers": signers,
            "untrusted": bad}
