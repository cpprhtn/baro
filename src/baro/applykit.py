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

이 폴더를 장비에서 관리자만 쓸 수 있는 위치(예: C:\\Program Files\\baro-kit)에 한 번 복사한다.
C:\\ 바로 아래 새 폴더는 기본으로 일반 사용자가 수정할 수 있어, 관리자가 실행할 스크립트가 바꿔치기될 수 있다
(관리자로 실행할 때 이 상태면 경고한다). install·apply·rollback을 관리자로 실행하면 앱 루트도 관리자만 쓰게 바꾼다.
baro-pubkey.b64는 이 장비가 처음 믿을 업데이트 서명 공개키다(한 줄에 하나). 설치 뒤에는
<앱 루트>\\baro\\trust.json이 기준이며, 키 교체는 서명된 신뢰 키 변경 문서로만 한다(직접 고치지 않는다).

처음 설치:  baro-apply.cmd install  -Root C:\\ProgramData\\<앱> -Package E:\\<앱>-<버전>.zip
업데이트:   baro-apply.cmd apply    -Root C:\\ProgramData\\<앱> -Package E:\\<앱>-<버전>.zip
롤백:       baro-apply.cmd rollback -Root C:\\ProgramData\\<앱> [-Version <버전>]
상태:       baro-apply.cmd status   -Root C:\\ProgramData\\<앱>
무결성:     baro-apply.cmd verify   -Root C:\\ProgramData\\<앱>
키 교체:    baro-apply.cmd trust    -Root C:\\ProgramData\\<앱> -Package E:\\<문서>.trust.json
실행:       C:\\ProgramData\\<앱>\\launch.cmd
apply·rollback에 -Restart를 붙이면 실행 중인 GUI 앱에 종료를 요청하고 같은 인자로 새 버전을 띄운다
(관리자로 실행해도 새 버전은 그 앱을 실행하던 사용자 권한으로 뜬다).

서버 모드(관리자): baro-apply.cmd service install -Root C:\\ProgramData\\<앱> [-Account NetworkService] [-FirewallPort 8000]
                    service start|stop|status|uninstall, service run(콘솔 실행, 관리자 불필요)
예약 작업(관리자): baro-apply.cmd schedule install -Root C:\\ProgramData\\<앱> -Daily 02:00 | -EveryMinutes 60 | -AtStartup
관리 명령:         C:\\ProgramData\\<앱>\\run.cmd <명령> [인자]   (예: run.cmd mysite-manage migrate)
서비스가 등록된 루트에서 apply·rollback은 서비스를 다시 시작하고 health_url을 확인한다(실패하면 되돌림, 19).
자동 업데이트(관리자): baro-apply.cmd update install -Root <루트> -Channel <채널 폴더> -Daily 02:00 [-Window 02:00-05:00]
                    update run(지금 확인)|status|pause|resume|uninstall. 빌드 PC에서 baro publish로 채널에 올린 버전만 받는다.

모든 명령에 -Json을 붙이면 기계가 읽는 결과를 출력한다. 기록은 <앱 루트>\\logs\\baro-apply.log.
종료 코드: 0 성공, 10 해시, 11 서명, 12 다운그레이드, 13 헬스체크 실패(적용 안 함), 14 위험한 zip,
15 다른 앱, 16 데이터 스키마 하향, 17 설치 상태, 18 신뢰 키 변경 거부, 19 서비스 시작·상태 확인 실패, 20 입출력, 30 다른 작업 실행 중, 40 언어 모드.

신뢰 키 ID: {key_ids}
공개키 파일 sha256: {pub_sha}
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


def script_text(name: str = "baro-apply.ps1") -> str:
    return resources.files("baro").joinpath(f"assets/{name}").read_text(encoding="utf-8-sig")


def make_kit(pubkey_pem: Path | list[Path], out_dir: Path, *, cert_thumbprint: str | None = None,
             timestamp_url: str | None = None) -> dict:
    """pubkey_pem이 여러 개면 장비가 처음부터 모두 믿는다(평소 키 + 오프라인 예비 키 권장)."""
    pems = list(pubkey_pem) if isinstance(pubkey_pem, (list, tuple)) else [pubkey_pem]
    out_dir = out_dir.resolve()
    if out_dir.exists() and any(out_dir.iterdir()):
        raise BaroError("io", f"출력 폴더가 비어 있지 않습니다: {out_dir}", hint="새 폴더를 지정하세요(기존 키트를 덮어쓰지 않음).")
    out_dir.mkdir(parents=True, exist_ok=True)
    blobs = list(dict.fromkeys(signing.cng_blob_from_pem(p) for p in pems))
    key_ids = [signing.key_id(b) for b in blobs]
    (out_dir / "baro-pubkey.b64").write_text("\n".join(blobs) + "\n", encoding="ascii")
    ps1 = out_dir / "baro-apply.ps1"
    ps1.write_text(script_text(), encoding="utf-8-sig")  # PS 5.1은 BOM이 있어야 한글을 UTF-8로 읽는다
    svc = out_dir / "baro-service.ps1"                    # 서버 모드·예약 작업(baro-apply.ps1이 dot-source)
    svc.write_text(script_text("baro-service.ps1"), encoding="utf-8-sig")
    upd = out_dir / "baro-update.ps1"                     # 자동 업데이트(baro-apply.ps1이 dot-source)
    upd.write_text(script_text("baro-update.ps1"), encoding="utf-8-sig")
    (out_dir / "baro-apply.cmd").write_bytes(_CMD.encode("utf-8"))

    warnings: list[str] = []
    sig_status = "없음(실행 정책 Bypass로 실행. CLM·AllSigned 환경에서는 --cert-thumbprint 필요)"
    if cert_thumbprint:
        with tempfile.TemporaryDirectory(prefix="baro-sign-") as td:
            sp = Path(td) / "sign.ps1"
            sp.write_text(_SIGN_PS, encoding="utf-8-sig")
            for target in (ps1, svc, upd):
                cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", sp,
                       "-File", target, "-Thumbprint", cert_thumbprint]
                if timestamp_url:
                    cmd += ["-Timestamp", timestamp_url]
                run(cmd, kind="signature", what=f"{target.name} Authenticode 서명",
                    hint="인증서가 CurrentUser\\My 또는 LocalMachine\\My에 있고 코드 서명 용도인지 확인하세요.")
        sigs = authenticode.check([ps1, svc, upd])
        sig_status = ", ".join(f"{p.name} {s.status} ({s.signer})" for p, s in sigs.items())
        # 서명 자체가 안 됐거나 깨진 것은 실패. 인증서 체인을 이 빌드 PC가 신뢰하지 않는 것(사설 CA)은
        # 장비에서는 괜찮을 수 있어 경고만.
        broken = {p.name: s.status for p, s in sigs.items() if s.status not in ("Valid", "UnknownError", "NotTrusted")}
        if broken:
            raise BaroError("signature", f"키트 스크립트의 Authenticode 서명이 올바르지 않습니다: {broken}",
                            hint=f"인증서·타임스탬프 설정을 확인하고 {out_dir}를 지운 뒤 다시 만드세요.")
        untrusted = [p.name for p, s in sigs.items() if not s.valid]
        if untrusted:
            warnings.append(f"이 빌드 PC가 서명 인증서의 체인을 신뢰하지 않습니다({', '.join(untrusted)}). "
                            "장비에 그 루트 인증서가 있으면 괜찮지만, AllSigned·WDAC 장비 한 대에서 실행되는지 먼저 확인하세요.")
    pub_sha = sha256_file(out_dir / "baro-pubkey.b64")
    (out_dir / "README.txt").write_text(_README.format(pub_sha=pub_sha, sig=sig_status, key_ids=", ".join(key_ids)), encoding="utf-8-sig")
    return {"kit": str(out_dir), "files": sorted(p.name for p in out_dir.iterdir()),
            "pubkey_sha256": pub_sha, "key_ids": key_ids, "script_signature": sig_status, "warnings": warnings}
