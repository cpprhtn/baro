"""Authenticode 서명 조회. Windows의 Get-AuthenticodeSignature를 한 번의 PowerShell 호출로 일괄 실행한다.

카탈로그 서명(System32의 OS DLL 대부분)도 Valid로 판정된다.
"""
from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import BaroError
from .util import run

_PS = r"""
param([string]$ListFile, [string]$OutFile)
$ErrorActionPreference = 'Stop'
$paths = [IO.File]::ReadAllLines($ListFile, [Text.Encoding]::UTF8)
$r = foreach ($p in $paths) {
    if (-not $p) { continue }
    # 깨진 PE·잠긴 파일은 환경에 따라 예외를 던진다(GitHub 러너 실측). 그 파일만 'Error'(신뢰 안 함)로 둔다.
    try {
        $s = Get-AuthenticodeSignature -LiteralPath $p
        $n = ''
        if ($s.SignerCertificate) {
            $n = $s.SignerCertificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false)
        }
        [pscustomobject]@{ path = $p; status = [string]$s.Status; signer = $n }
    } catch {
        [pscustomobject]@{ path = $p; status = 'Error'; signer = ''; error = $_.Exception.Message }
    }
}
$json = ConvertTo-Json -InputObject @($r) -Compress -Depth 3
[IO.File]::WriteAllText($OutFile, $json, (New-Object Text.UTF8Encoding $false))
"""


@dataclass(frozen=True)
class Signature:
    status: str   # Valid, NotSigned, HashMismatch, UnknownError, Error(조회 중 예외), Missing
    signer: str

    @property
    def valid(self) -> bool:
        return self.status == "Valid"


def check(paths: list[Path]) -> dict[Path, Signature]:
    if not paths:
        return {}
    if sys.platform != "win32":
        raise BaroError("runtime", "Authenticode 조회는 Windows에서만 됩니다.",
                        hint="v0.1 빌드는 Windows 빌드 PC가 필요합니다.")
    with tempfile.TemporaryDirectory(prefix="baro-sig-") as td:
        td = Path(td)
        script = td / "sig.ps1"
        script.write_text(_PS, encoding="utf-8-sig")  # PS 5.1은 BOM이 있어야 UTF-8로 읽는다
        lst = td / "list.txt"
        lst.write_text("\n".join(str(p) for p in paths), encoding="utf-8")
        out = td / "out.json"
        run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", script, "-ListFile", lst, "-OutFile", out],
            kind="runtime", what="Authenticode 서명 조회", timeout=900)
        rows = json.loads(out.read_text(encoding="utf-8") or "[]")
    by = {str(Path(r["path"])).lower(): Signature(r["status"], r.get("signer") or "") for r in rows}
    return {p: by.get(str(p).lower(), Signature("Missing", "")) for p in paths}
