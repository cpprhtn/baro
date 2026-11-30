"""`baro apply-kit`: 장비에 한 번 설치할 apply 키트를 만든다.

키트 = baro-apply.ps1 + baro-pubkey.b64(이 장비가 믿을 공개키) + baro-apply.cmd(실행 정책 우회 래퍼) + README.txt.
키트는 보안 승인을 받은 뒤 장비에 한 번 들여놓는다. 업데이트 패키지에는 키트를 넣지 않는다
(패키지가 자기 검증기를 바꿀 수 있으면 서명이 의미가 없기 때문).

WDAC·AppLocker로 PowerShell이 Constrained Language Mode가 되는 환경, 또는 실행 정책이 AllSigned로
강제된 환경에서는 스크립트에 Authenticode 서명이 필요하다(--cert-thumbprint).
"""
from __future__ import annotations

import tempfile
from importlib import resources
from pathlib import Path

from . import authenticode, signing
from .errors import BaroError
from .util import run, sha256_file

_CMD = (
    "@echo off\r\n"
    "rem baro apply 래퍼: 이번 실행에만 실행 정책을 우회한다(GPO로 강제된 정책은 우회되지 않음).\r\n"
    'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0baro-apply.ps1" %*\r\n'
    "exit /b %ERRORLEVEL%\r\n"
)

_README = """baro apply 키트

이 폴더를 장비의 신뢰할 수 있는 위치(예: C:\\baro-kit)에 한 번 복사한다.
baro-pubkey.b64는 이 장비가 받아들일 업데이트의 서명 공개키다. 바꾸지 않는다.

처음 설치:  baro-apply.cmd install  -Root C:\\apps\\<앱> -Package E:\\<앱>-<버전>.zip
업데이트:   baro-apply.cmd apply    -Root C:\\apps\\<앱> -Package E:\\<앱>-<버전>.zip
롤백:       baro-apply.cmd rollback -Root C:\\apps\\<앱> [-Version <버전>]
상태:       baro-apply.cmd status   -Root C:\\apps\\<앱>
무결성:     baro-apply.cmd verify   -Root C:\\apps\\<앱>
실행:       C:\\apps\\<앱>\\launch.cmd

모든 명령에 -Json을 붙이면 기계가 읽는 결과를 출력한다. 기록은 <앱 루트>\\logs\\baro-apply.log.
종료 코드: 0 성공, 10 해시, 11 서명, 12 다운그레이드, 13 헬스체크 실패(적용 안 함), 14 위험한 zip,
15 다른 앱, 16 데이터 스키마 하향, 17 설치 상태, 20 입출력, 30 다른 작업 실행 중, 40 언어 모드.

공개키 sha256: {pub_sha}
스크립트 서명: {sig}
"""

_SIGN_PS = r"""
param([string]$File, [string]$Thumbprint, [string]$Timestamp)
$ErrorActionPreference = 'Stop'
$cert = Get-ChildItem Cert:\CurrentUser\My, Cert:\LocalMachine\My -CodeSigningCert |
    Where-Object { $_.Thumbprint -eq $Thumbprint } | Select-Object -First 1
if (-not $cert) { throw "코드 서명 인증서를 찾을 수 없습니다: $Thumbprint" }
$p = @{ FilePath = $File; Certificate = $cert; HashAlgorithm = 'SHA256' }
if ($Timestamp) { $p.TimestampServer = $Timestamp }
$r = Set-AuthenticodeSignature @p
if (-not $r.SignerCertificate) { throw "서명 실패: $($r.StatusMessage)" }
"""


def script_text() -> str:
    return resources.files("baro").joinpath("assets/baro-apply.ps1").read_text(encoding="utf-8-sig")


def make_kit(pubkey_pem: Path, out_dir: Path, *, cert_thumbprint: str | None = None,
             timestamp_url: str | None = None) -> dict:
    out_dir = out_dir.resolve()
    if out_dir.exists() and any(out_dir.iterdir()):
        raise BaroError("io", f"출력 폴더가 비어 있지 않습니다: {out_dir}", hint="새 폴더를 지정하세요(기존 키트를 덮어쓰지 않음).")
    out_dir.mkdir(parents=True, exist_ok=True)
    blob = signing.cng_blob_from_pem(pubkey_pem)
    (out_dir / "baro-pubkey.b64").write_text(blob, encoding="ascii")
    ps1 = out_dir / "baro-apply.ps1"
    ps1.write_text(script_text(), encoding="utf-8-sig")  # PS 5.1은 BOM이 있어야 한글을 UTF-8로 읽는다
    (out_dir / "baro-apply.cmd").write_bytes(_CMD.encode("utf-8"))

    sig_status = "없음(실행 정책 Bypass로 실행. CLM·AllSigned 환경에서는 --cert-thumbprint 필요)"
    if cert_thumbprint:
        with tempfile.TemporaryDirectory(prefix="baro-sign-") as td:
            sp = Path(td) / "sign.ps1"
            sp.write_text(_SIGN_PS, encoding="utf-8-sig")
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", sp,
                   "-File", ps1, "-Thumbprint", cert_thumbprint]
            if timestamp_url:
                cmd += ["-Timestamp", timestamp_url]
            run(cmd, kind="signature", what="apply 스크립트 Authenticode 서명",
                hint="인증서가 CurrentUser\\My 또는 LocalMachine\\My에 있고 코드 서명 용도인지 확인하세요.")
        s = authenticode.check([ps1])[ps1]
        sig_status = f"{s.status} ({s.signer})"
    pub_sha = sha256_file(out_dir / "baro-pubkey.b64")
    (out_dir / "README.txt").write_text(_README.format(pub_sha=pub_sha, sig=sig_status), encoding="utf-8-sig")
    return {"kit": str(out_dir), "files": sorted(p.name for p in out_dir.iterdir()),
            "pubkey_sha256": pub_sha, "script_signature": sig_status}
