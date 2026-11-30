#Requires -Version 5.1
<#
.SYNOPSIS
    baro 장비 쪽 도구: 서명된 baro 패키지를 설치·적용·롤백한다.

.DESCRIPTION
    사용 예:
        baro-apply.cmd install  -Root C:\apps\vision-hmi -Package E:\vision-hmi-1.0.0.zip
        baro-apply.cmd apply    -Root C:\apps\vision-hmi -Package E:\vision-hmi-1.1.0.zip
        baro-apply.cmd rollback -Root C:\apps\vision-hmi [-Version 1.0.0]
        baro-apply.cmd status   -Root C:\apps\vision-hmi
        baro-apply.cmd verify   -Root C:\apps\vision-hmi

    앱 루트 레이아웃:
        releases\<ver>\  버전별 번들(설치 후 수정하지 않음)
        current.txt      현재 버전 포인터
        pending.json     전환 중 표시(있으면 다음 실행 때 이전 버전으로 복구)
        launch.cmd       현재 버전 실행(실행 전 미완료 전환 복구)
        baro\            이 스크립트와 공개키 사본(launch.cmd의 복구용)
        data\  logs\     업데이트·롤백해도 유지

    공개키: 스크립트 옆 baro-pubkey.b64(CNG ECCPUBLIC blob, `baro apply-kit`이 만든다).
    헬스체크는 포인터를 바꾸기 전에 새 버전 폴더에서 실행한다. 실패하면 적용하지 않는다.

    종료 코드:
        0 성공         2 사용법·인자    10 해시 불일치   11 서명 실패      12 다운그레이드
        13 헬스체크 실패(적용 안 함)    14 위험한 zip 항목  15 다른 앱 패키지
        16 데이터 스키마 하향 거부     17 설치 상태 불일치  20 입출력       30 다른 작업 실행 중
        40 PowerShell 언어 모드(FullLanguage 아님)
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('install', 'apply', 'rollback', 'recover', 'status', 'verify')]
    [string]$Action,
    [string]$Root,
    [string]$Package,
    [string]$Version,
    [string]$PubKeyFile,
    [int]$Keep = 3,
    [int]$HealthTimeoutSec = 120,
    [switch]$Force,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'
$ScriptVersion = '0.1.2'
if ($Json) {
    # 기계가 읽는 출력은 UTF-8로 고정(PowerShell 5.1 기본은 콘솔 코드 페이지, 예: CP949)
    [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
    $OutputEncoding = [Console]::OutputEncoding
}

if ($ExecutionContext.SessionState.LanguageMode -ne 'FullLanguage') {
    Write-Host "PowerShell 언어 모드가 $($ExecutionContext.SessionState.LanguageMode)입니다. 이 스크립트는 FullLanguage가 필요합니다."
    Write-Host '해결: 스크립트에 코드 서명을 하고(baro apply-kit --cert-thumbprint), 허용 목록(WDAC/AppLocker)에서 그 서명자를 허용하세요.'
    exit 40
}
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem, System.Web.Extensions

if (-not $PubKeyFile) { $PubKeyFile = Join-Path $PSScriptRoot 'baro-pubkey.b64' }
if (-not $Root) { Write-Host '-Root(앱 루트 폴더)가 필요합니다.'; exit 2 }
$Root = [IO.Path]::GetFullPath($Root).TrimEnd('\')
$Releases = Join-Path $Root 'releases'
$CurrentFile = Join-Path $Root 'current.txt'
$PendingFile = Join-Path $Root 'pending.json'
$LockFile = Join-Path $Root 'baro.lock'
$LogDir = Join-Path $Root 'logs'
$VersionPattern = '^\d+(\.\d+){1,3}$'
$ModulePattern = '^[A-Za-z_][A-Za-z0-9_.]*$'
$Reserved = @('CON', 'PRN', 'AUX', 'NUL', 'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9',
    'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9')
$Result = [ordered]@{ action = $Action; root = $Root; ok = $false; code = 0; from = $null; to = $null
    message = ''; warnings = @() }
$Serializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
$Serializer.MaxJsonLength = [int]::MaxValue

# ---------------------------------------------------------------- 공통

function Complete-Action([int]$Code, [string]$Message) {
    $Result.code = $Code
    $Result.ok = ($Code -eq 0)
    $Result.message = $Message
    if ($Action -ne 'status') {
        try {
            if (-not (Test-Path -LiteralPath $LogDir)) { [void][IO.Directory]::CreateDirectory($LogDir) }
            $entry = [ordered]@{ time = (Get-Date).ToString('o'); user = "$env:USERDOMAIN\$env:USERNAME"
                computer = $env:COMPUTERNAME; script = $ScriptVersion }
            foreach ($k in $Result.Keys) { $entry[$k] = $Result[$k] }
            Add-Content -LiteralPath (Join-Path $LogDir 'baro-apply.log') -Value ($entry | ConvertTo-Json -Compress -Depth 5) -Encoding UTF8
        } catch { }
    }
    if ($Json) { $Result | ConvertTo-Json -Depth 5 }
    else {
        Write-Host $Message
        foreach ($w in $Result.warnings) { Write-Host "  경고: $w" }
    }
    exit $Code
}

function Add-Warning([string]$Text) { $Result.warnings += $Text }

function Invoke-WithRetry([scriptblock]$Block, [int]$Tries = 40) {
    for ($i = 1; ; $i++) {
        try { return & $Block }
        catch [System.IO.IOException], [System.UnauthorizedAccessException] {
            if ($i -ge $Tries) { throw }
            Start-Sleep -Milliseconds 50
        }
    }
}

# 폴더 이동·삭제용. 압축을 푼 직후에는 백신이 새 파일(특히 exe·dll)을 검사하느라 잡고 있어
# 몇 초~수십 초 동안 액세스 거부가 난다(pywin32 번들에서 2초 재시도로는 실패한 적이 있다).
function Invoke-WithBackoff([scriptblock]$Block, [string]$What, [int]$MaxSeconds = 60) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $delay = 100
    for ($i = 1; ; $i++) {
        try {
            $r = & $Block
            if ($i -gt 1) { Add-Warning "$What 재시도 $($i - 1)회, $([math]::Round($sw.Elapsed.TotalSeconds, 1))초 대기(백신 검사로 보임)" }
            return $r
        }
        catch [System.IO.IOException], [System.UnauthorizedAccessException] {
            if ($sw.Elapsed.TotalSeconds -ge $MaxSeconds) { throw }
            Start-Sleep -Milliseconds $delay
            $delay = [math]::Min($delay * 2, 2000)
        }
    }
}

function Write-FileDurable([string]$Path, [byte[]]$Bytes) {
    $fs = New-Object IO.FileStream($Path, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $fs.Write($Bytes, 0, $Bytes.Length); $fs.Flush($true) } finally { $fs.Dispose() }
}

function Set-FileAtomic([string]$Path, [string]$Text) {
    # 임시 파일을 flush한 뒤 ReplaceFileW로 교체. 읽는 쪽이 FILE_SHARE_DELETE로 열고 있어도 성공한다.
    # $null을 넘기면 PowerShell이 ""로 바꿔 실패하므로 [NullString]::Value를 쓴다.
    $tmp = "$Path.tmp"
    Write-FileDurable $tmp ([Text.Encoding]::UTF8.GetBytes($Text))
    Invoke-WithRetry {
        if (Test-Path -LiteralPath $Path) { [IO.File]::Replace($tmp, $Path, [NullString]::Value) }
        else { [IO.File]::Move($tmp, $Path) }
    } | Out-Null
}

function Get-FileSha256([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $fs = [IO.File]::OpenRead($Path)
    try { return ([BitConverter]::ToString($sha.ComputeHash($fs)) -replace '-', '').ToLowerInvariant() }
    finally { $fs.Dispose(); $sha.Dispose() }
}

function ConvertFrom-JsonBytes([byte[]]$Bytes) {
    $text = [Text.Encoding]::UTF8.GetString($Bytes)
    if ($text.Length -gt 0 -and $text[0] -eq [char]0xFEFF) { $text = $text.Substring(1) }
    return $Serializer.DeserializeObject($text)
}

function Read-Manifest([string]$ReleaseDir) {
    $p = Join-Path $ReleaseDir 'manifest.json'
    if (-not (Test-Path -LiteralPath $p)) { return $null }
    return ConvertFrom-JsonBytes ([IO.File]::ReadAllBytes($p))
}

function Get-Field($Map, [string]$Key, $Default) {
    if ($null -ne $Map -and $Map.ContainsKey($Key) -and $null -ne $Map[$Key]) { return $Map[$Key] }
    return $Default
}

function Read-Current {
    if (-not (Test-Path -LiteralPath $CurrentFile)) { return $null }
    $fs = New-Object IO.FileStream($CurrentFile, [IO.FileMode]::Open, [IO.FileAccess]::Read,
        ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
    try { $r = New-Object IO.StreamReader($fs); return $r.ReadToEnd().Trim() } finally { $fs.Dispose() }
}

function Test-Signature([byte[]]$Data, [string]$SigB64) {
    if (-not (Test-Path -LiteralPath $PubKeyFile)) {
        Complete-Action 11 "공개키 파일이 없습니다: $PubKeyFile (baro apply-kit으로 만든 키트를 쓰세요)"
    }
    try {
        $blob = [Convert]::FromBase64String(([IO.File]::ReadAllText($PubKeyFile)).Trim())
        $sig = [Convert]::FromBase64String($SigB64.Trim())
    } catch { return $false }
    $key = [Security.Cryptography.CngKey]::Import($blob, [Security.Cryptography.CngKeyBlobFormat]::EccPublicBlob)
    $ecdsa = New-Object Security.Cryptography.ECDsaCng($key)
    try {
        $ecdsa.HashAlgorithm = [Security.Cryptography.CngAlgorithm]::Sha256
        return $ecdsa.VerifyData($Data, $sig)
    } finally { $ecdsa.Dispose(); $key.Dispose() }
}

function Test-SafeEntry([string]$Name) {
    if ([string]::IsNullOrWhiteSpace($Name)) { return $false }
    if ($Name.StartsWith('/') -or $Name.StartsWith('\') -or $Name.Contains(':') -or $Name.Contains('\')) { return $false }
    foreach ($seg in $Name.Split('/')) {
        if ($seg -eq '' -or $seg -eq '..' -or $seg -eq '.') { return $false }
        if ($seg.EndsWith(' ') -or $seg.EndsWith('.')) { return $false }
        if ($Reserved -contains ($seg.Split('.')[0].ToUpperInvariant())) { return $false }
    }
    return $true
}

function Open-Lock {
    if (-not (Test-Path -LiteralPath $Root)) { [void][IO.Directory]::CreateDirectory($Root) }
    try { return [IO.File]::Open($LockFile, 'OpenOrCreate', 'ReadWrite', 'None') }
    catch { Complete-Action 30 '다른 baro 작업이 실행 중입니다. 끝난 뒤 다시 실행하세요.' }
}

function Invoke-Recover {
    $acts = @()
    if (Test-Path -LiteralPath $PendingFile) {
        $from = $null
        try { $from = Get-Field (ConvertFrom-JsonBytes ([IO.File]::ReadAllBytes($PendingFile))) 'from' $null } catch { }
        if ($from) { Set-FileAtomic $CurrentFile $from; $acts += "미완료 전환 → $from 으로 복구" }
        Remove-Item -LiteralPath $PendingFile -Force
    }
    if (Test-Path -LiteralPath $Releases) {
        Get-ChildItem -LiteralPath $Releases -Directory -Filter '*.staging' | ForEach-Object {
            Remove-Item -LiteralPath $_.FullName -Recurse -Force; $acts += "스테이징 정리 $($_.Name)"
        }
    }
    Get-ChildItem -LiteralPath $Root -File -Filter '*.tmp' -ErrorAction SilentlyContinue | ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Force; $acts += "임시 파일 정리 $($_.Name)"
    }
    return , $acts
}

function Get-Releases {
    # 완전한(manifest.json이 있는) 버전 폴더를 버전 내림차순으로
    if (-not (Test-Path -LiteralPath $Releases)) { return @() }
    $list = foreach ($d in (Get-ChildItem -LiteralPath $Releases -Directory)) {
        if ($d.Name -match $VersionPattern -and (Test-Path -LiteralPath (Join-Path $d.FullName 'manifest.json'))) {
            [pscustomobject]@{ Version = $d.Name; Path = $d.FullName; Sort = [version]$d.Name }
        }
    }
    return @($list | Sort-Object Sort -Descending)
}

function Test-ReleaseIntegrity([string]$Dir) {
    # 매니페스트 서명 + 모든 파일 해시. 반환: 0 정상 / 10 해시 / 11 서명
    $mPath = Join-Path $Dir 'manifest.json'
    $sPath = Join-Path $Dir 'manifest.sig'
    if (-not (Test-Path -LiteralPath $mPath) -or -not (Test-Path -LiteralPath $sPath)) { return 11 }
    $mBytes = [IO.File]::ReadAllBytes($mPath)
    if (-not (Test-Signature $mBytes ([IO.File]::ReadAllText($sPath)))) { return 11 }
    $m = ConvertFrom-JsonBytes $mBytes
    foreach ($rel in $m['files'].Keys) {
        $p = Join-Path $Dir ($rel -replace '/', '\')
        if (-not (Test-Path -LiteralPath $p)) { return 10 }
        if ((Get-FileSha256 $p) -ne ([string]$m['files'][$rel]).ToLowerInvariant()) { return 10 }
    }
    return 0
}

# ---------------------------------------------------------------- 패키지

function Open-VerifiedPackage {
    # 서명·항목·버전 검사를 통과한 패키지 정보를 돌려준다. 실패하면 Complete-Action으로 종료.
    if (-not $Package) { Complete-Action 2 '-Package(업데이트 zip)가 필요합니다.' }
    if (-not (Test-Path -LiteralPath $Package)) { Complete-Action 2 "패키지가 없습니다: $Package" }
    $zip = [IO.Compression.ZipFile]::OpenRead([IO.Path]::GetFullPath($Package))
    $mEntry = $zip.GetEntry('manifest.json'); $sEntry = $zip.GetEntry('manifest.sig')
    if (-not $mEntry -or -not $sEntry) { $zip.Dispose(); Complete-Action 11 '패키지에 manifest.json 또는 manifest.sig가 없습니다(서명되지 않은 패키지).' }
    $ms = New-Object IO.MemoryStream; $s = $mEntry.Open(); $s.CopyTo($ms); $s.Dispose(); $mBytes = $ms.ToArray()
    $ms = New-Object IO.MemoryStream; $s = $sEntry.Open(); $s.CopyTo($ms); $s.Dispose(); $sig = [Text.Encoding]::ASCII.GetString($ms.ToArray())
    if (-not (Test-Signature $mBytes $sig)) { $zip.Dispose(); Complete-Action 11 '서명 검증 실패: 이 장비의 공개키로 서명된 패키지가 아닙니다.' }
    $m = ConvertFrom-JsonBytes $mBytes
    $ver = [string](Get-Field $m 'version' '')
    if ($ver -notmatch $VersionPattern) { $zip.Dispose(); Complete-Action 2 "패키지 버전 형식이 잘못됐습니다: $ver" }
    $files = $m['files']
    foreach ($e in $zip.Entries) {
        if ($e.FullName -eq 'manifest.json' -or $e.FullName -eq 'manifest.sig') { continue }
        if ($e.FullName.EndsWith('/')) { continue }
        if (-not (Test-SafeEntry $e.FullName)) { $zip.Dispose(); Complete-Action 14 "위험한 zip 항목: $($e.FullName)" }
        if (-not $files.ContainsKey($e.FullName)) { $zip.Dispose(); Complete-Action 14 "매니페스트에 없는 zip 항목: $($e.FullName)" }
    }
    foreach ($rel in $files.Keys) {
        if (-not $zip.GetEntry($rel)) { $zip.Dispose(); Complete-Action 10 "패키지에 파일이 빠졌습니다: $rel" }
    }
    return @{ Zip = $zip; Manifest = $m; ManifestBytes = $mBytes; Signature = $sig; Version = $ver
        AppId = [string](Get-Field $m 'app_id' ''); Schema = [int](Get-Field $m 'data_schema' 1) }
}

function Test-PathLengths($Pkg) {
    $base = (Join-Path $Releases "$($Pkg.Version).staging").Length + 1
    $longest = 0; $name = ''
    foreach ($rel in $Pkg.Manifest['files'].Keys) { if ($rel.Length -gt $longest) { $longest = $rel.Length; $name = $rel } }
    if ($base + $longest -gt 259) {
        $Pkg.Zip.Dispose()
        Complete-Action 20 ("경로가 260자를 넘습니다($($base + $longest)자): $name`n해결: 앱 루트를 더 짧은 경로(예: C:\apps\<이름>)로 옮기세요.")
    }
}

function Expand-Staging($Pkg) {
    if (-not (Test-Path -LiteralPath $Releases)) { [void][IO.Directory]::CreateDirectory($Releases) }
    $staging = Join-Path $Releases "$($Pkg.Version).staging"
    if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
    [void][IO.Directory]::CreateDirectory($staging)
    $buf = New-Object byte[] 1048576
    foreach ($rel in $Pkg.Manifest['files'].Keys) {
        $dest = Join-Path $staging ($rel -replace '/', '\')
        $dir = [IO.Path]::GetDirectoryName($dest)
        if (-not [IO.Directory]::Exists($dir)) { [void][IO.Directory]::CreateDirectory($dir) }
        $sha = [Security.Cryptography.SHA256]::Create()
        $in = $Pkg.Zip.GetEntry($rel).Open()
        $out = New-Object IO.FileStream($dest, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try {
            while (($n = $in.Read($buf, 0, $buf.Length)) -gt 0) {
                [void]$sha.TransformBlock($buf, 0, $n, $null, 0)
                $out.Write($buf, 0, $n)
            }
            [void]$sha.TransformFinalBlock($buf, 0, 0)
            $out.Flush($true)
            $hex = ([BitConverter]::ToString($sha.Hash) -replace '-', '').ToLowerInvariant()
        } finally { $out.Dispose(); $in.Dispose(); $sha.Dispose() }
        if ($hex -ne ([string]$Pkg.Manifest['files'][$rel]).ToLowerInvariant()) {
            $Pkg.Zip.Dispose()
            Remove-Item -LiteralPath $staging -Recurse -Force
            Complete-Action 10 "해시 불일치: $rel (패키지가 손상되었거나 변조됨)"
        }
    }
    Write-FileDurable (Join-Path $staging 'manifest.json') $Pkg.ManifestBytes
    Write-FileDurable (Join-Path $staging 'manifest.sig') ([Text.Encoding]::ASCII.GetBytes($Pkg.Signature))
    return $staging
}

function Invoke-HealthCheck([string]$Dir, $Manifest) {
    $h = Get-Field $Manifest 'health' $null
    $type = [string](Get-Field $h 'type' 'none')
    if ($type -eq 'none') { return @{ ok = $true; detail = '헬스체크 없음' } }
    $py = Join-Path $Dir 'runtime\python.exe'
    if (-not (Test-Path -LiteralPath $py)) { return @{ ok = $false; detail = "runtime\python.exe가 없습니다" } }
    $module = [string](Get-Field $h 'module' '')
    if ($module -notmatch $ModulePattern) { return @{ ok = $false; detail = "헬스체크 모듈 이름이 잘못됨: $module" } }
    if ($type -eq 'import') {
        $code = "import importlib; importlib.import_module('$module')"
    } elseif ($type -eq 'call') {
        $func = [string](Get-Field $h 'function' '')
        if ($func -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') { return @{ ok = $false; detail = "헬스체크 함수 이름이 잘못됨: $func" } }
        # 통과 = None, True, 정수 0. (True == 1이므로 `r in (None, 0, True)`로 쓰면 1·False도 통과해 버린다)
        $code = "import importlib, sys; r = getattr(importlib.import_module('$module'), '$func')(); sys.exit(0 if (r is None or r is True or (type(r) is int and r == 0)) else 1)"
    } else { return @{ ok = $false; detail = "알 수 없는 헬스체크 종류: $type" } }

    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $py
    $psi.Arguments = '-B -c "' + $code + '"'
    $psi.WorkingDirectory = $Dir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    foreach ($k in @($psi.EnvironmentVariables.Keys)) { if ($k -like 'PYTHON*') { $psi.EnvironmentVariables.Remove($k) } }
    $psi.EnvironmentVariables['BARO_HEALTHCHECK'] = '1'
    $psi.EnvironmentVariables['BARO_DATA'] = (Join-Path $Root 'data')
    $p = [Diagnostics.Process]::Start($psi)
    $errTask = $p.StandardError.ReadToEndAsync()
    $outTask = $p.StandardOutput.ReadToEndAsync()
    if (-not $p.WaitForExit($HealthTimeoutSec * 1000)) {
        try { $p.Kill() } catch { }
        return @{ ok = $false; detail = "헬스체크 시간 초과($HealthTimeoutSec 초)" }
    }
    $err = $errTask.Result
    if ($p.ExitCode -ne 0) {
        $tail = if ($err.Length -gt 800) { $err.Substring($err.Length - 800) } else { $err }
        return @{ ok = $false; detail = "헬스체크 실패(exit $($p.ExitCode)): $($tail.Trim())" }
    }
    return @{ ok = $true; detail = "$type $module 통과" }
}

function Install-Staging([string]$Staging, [string]$Ver) {
    $final = Join-Path $Releases $Ver
    if (Test-Path -LiteralPath $final) {
        try { Invoke-WithBackoff { Remove-Item -LiteralPath $final -Recurse -Force -ErrorAction Stop } "기존 $Ver 폴더 삭제" | Out-Null }
        catch { Complete-Action 20 "기존 $Ver 폴더를 지울 수 없습니다(실행 중인 프로세스가 사용 중일 수 있음): $final" }
    }
    try { Invoke-WithBackoff { [IO.Directory]::Move($Staging, $final) } "스테이징 폴더 이름 바꾸기" | Out-Null }
    catch { Complete-Action 20 "스테이징 폴더 이름을 60초 동안 바꾸지 못했습니다(백신 검사 중일 수 있음). 잠시 뒤 다시 실행하세요: $($_.Exception.Message)" }
    return $final
}

function Switch-Current([string]$From, [string]$To) {
    Set-FileAtomic $PendingFile (@{ from = $From; to = $To } | ConvertTo-Json -Compress)
    Set-FileAtomic $CurrentFile $To
    Remove-Item -LiteralPath $PendingFile -Force
}

function Remove-OldReleases([string[]]$Protect) {
    $all = Get-Releases
    $kept = 0
    foreach ($r in $all) {
        if ($Protect -contains $r.Version) { continue }
        $kept++
        if ($kept -le [Math]::Max(0, $Keep - $Protect.Count)) { continue }
        try { Remove-Item -LiteralPath $r.Path -Recurse -Force }
        catch { Add-Warning "이전 버전 $($r.Version) 폴더를 지우지 못했습니다(사용 중일 수 있음)." }
    }
}

function Write-RootLauncher {
    $kit = Join-Path $Root 'baro'
    if (-not (Test-Path -LiteralPath $kit)) { [void][IO.Directory]::CreateDirectory($kit) }
    $selfDir = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
    if ($selfDir -ne $kit) {
        Copy-Item -LiteralPath $PSCommandPath -Destination (Join-Path $kit 'baro-apply.ps1') -Force
        Copy-Item -LiteralPath $PubKeyFile -Destination (Join-Path $kit 'baro-pubkey.b64') -Force
        $cmd = Join-Path $PSScriptRoot 'baro-apply.cmd'
        if (Test-Path -LiteralPath $cmd) { Copy-Item -LiteralPath $cmd -Destination (Join-Path $kit 'baro-apply.cmd') -Force }
    }
    $launch = @(
        '@echo off',
        'rem baro가 생성한 앱 루트 런처: 미완료 전환을 복구한 뒤 current.txt가 가리키는 버전을 실행한다.',
        'setlocal',
        'set "BARO_ROOT=%~dp0"',
        'if exist "%BARO_ROOT%pending.json" powershell -NoProfile -ExecutionPolicy Bypass -File "%BARO_ROOT%baro\baro-apply.ps1" recover -Root "%BARO_ROOT%." >nul 2>&1',
        'set /p BARO_VER=<"%BARO_ROOT%current.txt"',
        'call "%BARO_ROOT%releases\%BARO_VER%\launch.cmd" %*'
    ) -join "`r`n"
    [IO.File]::WriteAllText((Join-Path $Root 'launch.cmd'), $launch + "`r`n", [Text.Encoding]::ASCII)
    foreach ($d in 'data', 'logs') { [void][IO.Directory]::CreateDirectory((Join-Path $Root $d)) }
}

# ---------------------------------------------------------------- 동작

function Invoke-Install {
    $lock = Open-Lock
    if (Read-Current) { Complete-Action 17 "이미 설치돼 있습니다(현재 $(Read-Current)). 업데이트는 apply를 쓰세요." }
    [void](Invoke-Recover)
    $pkg = Open-VerifiedPackage
    $Result.to = $pkg.Version
    Test-PathLengths $pkg
    $staging = Expand-Staging $pkg
    $pkg.Zip.Dispose()
    $hc = Invoke-HealthCheck $staging $pkg.Manifest
    if (-not $hc.ok) { Remove-Item -LiteralPath $staging -Recurse -Force; Complete-Action 13 "헬스체크 실패로 설치하지 않았습니다. $($hc.detail)" }
    [void](Install-Staging $staging $pkg.Version)
    Set-FileAtomic $CurrentFile $pkg.Version
    Write-RootLauncher
    $lock.Dispose()
    Complete-Action 0 "설치 완료: $($pkg.AppId) $($pkg.Version) ($($hc.detail)). 실행: $(Join-Path $Root 'launch.cmd')"
}

function Invoke-Apply {
    $lock = Open-Lock
    [void](Invoke-Recover)
    $cur = Read-Current
    if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다. 처음에는 install을 쓰세요.' }
    $Result.from = $cur
    $curM = Read-Manifest (Join-Path $Releases $cur)
    $pkg = Open-VerifiedPackage
    $Result.to = $pkg.Version
    $curApp = [string](Get-Field $curM 'app_id' '')
    if ($curApp -and $pkg.AppId -ne $curApp) { $pkg.Zip.Dispose(); Complete-Action 15 "다른 앱의 패키지입니다(설치: $curApp, 패키지: $($pkg.AppId))." }
    if ([version]$pkg.Version -le [version]$cur) {
        $pkg.Zip.Dispose(); Complete-Action 12 "다운그레이드 거부: 현재 $cur, 패키지 $($pkg.Version). 이전 버전으로 가려면 rollback을 쓰세요."
    }
    $curSchema = [int](Get-Field $curM 'data_schema' 1)
    if ($pkg.Schema -lt $curSchema -and -not $Force) {
        $pkg.Zip.Dispose(); Complete-Action 16 "데이터 스키마가 낮아집니다($curSchema → $($pkg.Schema)). 의도한 것이면 -Force."
    }
    if ($pkg.Schema -gt $curSchema) { Add-Warning "데이터 스키마가 올라갑니다($curSchema → $($pkg.Schema)). 이 업데이트 뒤에는 자동 롤백이 막힙니다." }
    Test-PathLengths $pkg
    $staging = Expand-Staging $pkg
    $pkg.Zip.Dispose()
    $hc = Invoke-HealthCheck $staging $pkg.Manifest
    if (-not $hc.ok) { Remove-Item -LiteralPath $staging -Recurse -Force; Complete-Action 13 "헬스체크 실패로 적용하지 않았습니다(현재 $cur 유지). $($hc.detail)" }
    [void](Install-Staging $staging $pkg.Version)
    Switch-Current $cur $pkg.Version
    Remove-OldReleases @($pkg.Version, $cur)
    $lock.Dispose()
    Complete-Action 0 "적용 완료: $cur → $($pkg.Version) ($($hc.detail)). 실행 중인 앱은 재시작해야 새 버전으로 바뀝니다."
}

function Invoke-Rollback {
    $lock = Open-Lock
    [void](Invoke-Recover)
    $cur = Read-Current
    if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다.' }
    $Result.from = $cur
    $all = Get-Releases
    if ($Version) {
        $target = $all | Where-Object { $_.Version -eq $Version } | Select-Object -First 1
        if (-not $target) { Complete-Action 17 "장비에 $Version 버전이 없습니다. 있는 버전: $(($all | ForEach-Object Version) -join ', ')" }
    } else {
        $target = $all | Where-Object { $_.Sort -lt [version]$cur } | Select-Object -First 1
        if (-not $target) { Complete-Action 17 "현재 $cur 보다 낮은 버전이 장비에 없습니다." }
    }
    if ($target.Version -eq $cur) { Complete-Action 17 "이미 $cur 입니다." }
    $Result.to = $target.Version
    $curSchema = [int](Get-Field (Read-Manifest (Join-Path $Releases $cur)) 'data_schema' 1)
    $tgtSchema = [int](Get-Field (Read-Manifest $target.Path) 'data_schema' 1)
    if ($tgtSchema -lt $curSchema -and -not $Force) {
        Complete-Action 16 "데이터 스키마가 낮아져 롤백을 막았습니다($curSchema → $tgtSchema). 데이터를 직접 확인한 뒤 -Force로 실행하세요."
    }
    $integrity = Test-ReleaseIntegrity $target.Path
    if ($integrity -ne 0) { Complete-Action $integrity "롤백 대상 $($target.Version)의 무결성 검사 실패(손상·변조). 롤백하지 않았습니다." }
    Switch-Current $cur $target.Version
    $lock.Dispose()
    Complete-Action 0 "롤백 완료: $cur → $($target.Version). 실행 중인 앱은 재시작해야 바뀝니다."
}

function Invoke-RecoverAction {
    $lock = Open-Lock
    $acts = Invoke-Recover
    $lock.Dispose()
    if ($acts.Count -eq 0) { Complete-Action 0 '복구할 것이 없습니다.' }
    foreach ($a in $acts) { Add-Warning $a }
    $Result.to = Read-Current
    Complete-Action 0 "복구 완료(현재 $($Result.to))."
}

function Invoke-Status {
    $cur = Read-Current
    $rels = Get-Releases | ForEach-Object {
        $m = Read-Manifest $_.Path
        [ordered]@{ version = $_.Version; app_id = (Get-Field $m 'app_id' ''); data_schema = (Get-Field $m 'data_schema' 1); current = ($_.Version -eq $cur) }
    }
    $Result.to = $cur
    $Result['releases'] = @($rels)
    $Result['pending'] = (Test-Path -LiteralPath $PendingFile)
    $Result['language_mode'] = [string]$ExecutionContext.SessionState.LanguageMode
    $Result['powershell'] = $PSVersionTable.PSVersion.ToString()
    $Result['pubkey'] = (Test-Path -LiteralPath $PubKeyFile)
    $Result['script_version'] = $ScriptVersion
    if (-not $Json) {
        Write-Host "앱 루트: $Root"
        Write-Host "현재 버전: $(if ($cur) { $cur } else { '(설치 안 됨)' })$(if ($Result['pending']) { '  (미완료 전환 있음: recover 필요)' })"
        foreach ($r in $rels) { Write-Host ("  {0} {1,-10} app={2} schema={3}" -f $(if ($r.current) { '*' } else { ' ' }), $r.version, $r.app_id, $r.data_schema) }
        Write-Host "PowerShell $($Result['powershell']) / $($Result['language_mode']) / 공개키 $(if ($Result['pubkey']) { '있음' } else { '없음' }) / 스크립트 $ScriptVersion"
        exit 0
    }
    Complete-Action 0 'status'
}

function Invoke-Verify {
    $cur = Read-Current
    if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다.' }
    $Result.to = $cur
    $code = Test-ReleaseIntegrity (Join-Path $Releases $cur)
    switch ($code) {
        0 { Complete-Action 0 "verify OK: $cur (서명·파일 해시 일치)" }
        10 { Complete-Action 10 "verify 실패: $cur 의 파일이 매니페스트와 다릅니다(손상·변조·자기 쓰기)." }
        default { Complete-Action 11 "verify 실패: $cur 의 매니페스트 서명이 유효하지 않습니다." }
    }
}

try {
    switch ($Action) {
        'install' { Invoke-Install }
        'apply' { Invoke-Apply }
        'rollback' { Invoke-Rollback }
        'recover' { Invoke-RecoverAction }
        'status' { Invoke-Status }
        'verify' { Invoke-Verify }
    }
} catch {
    Complete-Action 20 "입출력 오류: $($_.Exception.GetType().Name): $($_.Exception.Message)"
}
