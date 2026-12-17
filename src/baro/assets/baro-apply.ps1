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
        baro-apply.cmd trust    -Root C:\apps\vision-hmi -Package E:\rotate-2027.trust.json
        apply·rollback에 -Restart: 실행 중인 GUI 앱에 종료를 요청하고 같은 인자로 새 버전을 띄운다.
        baro-apply.cmd service install -Root C:\apps\api [-Account NetworkService] [-FirewallPort 8000]
        baro-apply.cmd schedule install -Root C:\apps\train -Daily 02:00
        서버 모드·예약 작업은 baro-service.ps1(같은 폴더)에 있다. 서비스가 등록된 루트에서 apply·rollback은
        서비스를 정지 → (pre_start) → 전환 → 시작 → health_url 확인, 실패하면 이전 버전으로 되돌린다(19).
        baro-apply.cmd update install -Root C:\ProgramData\x -Channel \\nas\baro\x\all -Daily 02:00 [-Window 02:00-05:00]
        자동 업데이트는 baro-update.ps1(같은 폴더)에 있다. `baro publish`가 쓴 서명된 채널 인덱스만 따른다.

    앱 루트 레이아웃:
        releases\<ver>\  버전별 번들(설치 후 수정하지 않음)
        current.txt      현재 버전 포인터
        pending.json     전환 중 표시(있으면 다음 실행 때 이전 버전으로 복구)
        launch.cmd       현재 버전 실행(실행 전 미완료 전환 복구)
        baro\            이 스크립트와 공개키 사본(launch.cmd의 복구용), trust.json(신뢰 키 목록)
        data\  logs\     업데이트·롤백해도 유지

    신뢰 키: 처음에는 스크립트 옆 baro-pubkey.b64(줄마다 CNG ECCPUBLIC blob 하나, `baro apply-kit`이 만든다).
    설치 뒤에는 <루트>\baro\trust.json. 키 교체는 지금 믿는 키로 서명한 신뢰 키 변경 문서(`baro trust`)로만 한다.
    그 문서는 trust 명령으로 적용하거나, 업데이트 패키지 안(baro-trust.json)에 넣어 apply 때 함께 적용한다.
    헬스체크는 포인터를 바꾸기 전에 새 버전 폴더에서 실행한다. 실패하면 적용하지 않는다.

    종료 코드:
        0 성공         2 사용법·인자    10 해시 불일치   11 서명 실패      12 다운그레이드
        13 헬스체크 실패(적용 안 함)    14 위험한 zip 항목  15 다른 앱 패키지
        16 데이터 스키마 하향 거부     17 설치 상태 불일치  18 신뢰 키 변경 거부
        19 서비스 시작·상태 확인 실패(가능하면 이전 버전으로 되돌림)
        20 입출력       30 다른 작업 실행 중   40 PowerShell 언어 모드(FullLanguage 아님)
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('install', 'apply', 'rollback', 'recover', 'status', 'verify', 'trust', 'service', 'schedule', 'update')]
    [string]$Action,
    [Parameter(Position = 1)]
    [string]$Op,
    [string]$Root,
    [string]$Package,
    [string]$Version,
    [string]$PubKeyFile,
    [int]$Keep = 3,
    [int]$HealthTimeoutSec = 120,
    [switch]$Restart,
    [int]$RestartTimeoutSec = 30,
    [switch]$NoRestart,
    [string]$Account,
    [int]$FirewallPort,
    [string]$Daily,
    [int]$EveryMinutes,
    [switch]$AtStartup,
    [switch]$Force,
    [string]$Channel,            # update: 채널 폴더(baro publish 대상)
    [string]$Window,             # update: 적용 시간대 HH:mm-HH:mm (밖이면 내려받기만)
    [string]$ReportTo,           # update: 상태 보고를 쓸 공유 폴더
    [switch]$SourceCredential,   # update install: 공유 접근용 읽기 전용 계정(워크그룹 NAS)
    [switch]$AllowTrustChange,   # update install: 패키지 속 신뢰 키 변경을 무인 적용 허용
    [switch]$AllowSchemaUp,      # update install: 데이터 스키마 상향을 무인 적용 허용
    [switch]$UpdateMode,         # 내부용: update run이 부르는 apply(헬스체크를 빈 데이터 폴더로)
    [switch]$Json
)

$ErrorActionPreference = 'Stop'
$ApplyScriptPath = $PSCommandPath   # dot-source한 파일의 함수 안에서는 $PSCommandPath가 그 파일을 가리킬 수 있다
$ScriptVersion ='0.3.0'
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
$TrustFile = Join-Path $Root 'baro\trust.json'
$TrustEntry = 'baro-trust.json'   # 업데이트 패키지 안의 신뢰 키 변경 문서(매니페스트 밖, 자체 서명)
$script:Trust = $null
$LogDir = Join-Path $Root 'logs'
$VersionPattern = '^\d{1,9}(\.\d{1,9}){1,3}$'   # 자리 수 상한: [int] 변환이 넘치지 않게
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
    # 조회와, 할 일이 없었던 자동 업데이트 확인(몇 분마다 돈다)은 기록하지 않는다. 적용은 자식 apply가 기록한다.
    $quiet = ($Action -eq 'status') -or ($Action -eq 'update' -and ($Op -eq 'status' -or ($Op -eq 'run' -and $Code -in 0, 30)))
    if (-not $quiet) {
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
    try { $r = New-Object IO.StreamReader($fs); $v = $r.ReadToEnd().Trim() } finally { $fs.Dispose() }
    # 이 값은 releases\<값>\ 경로가 된다. 버전 형식이 아니면(예: ..\..\Users\Public\x) 다른 곳의 파일을 실행하게 된다.
    if ($v -and $v -notmatch $VersionPattern) {
        $shown = if ($v.Length -gt 40) { $v.Substring(0, 40) + '…' } else { $v }
        Complete-Action 17 "current.txt 값이 버전 형식이 아닙니다('$shown'). 변조됐을 수 있습니다. 앱 루트를 확인한 뒤 다시 install하세요."
    }
    if (-not $v) { return $null }
    return $v
}

function Get-BytesSha256Hex([byte[]]$Bytes) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($Bytes)) -replace '-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
}

function ConvertFrom-KeyBlob([string]$B64) {
    # 공개키 blob(base64) → @{ id; key }. 키 ID = blob sha256 앞 16자(`baro keygen`·`baro trust`와 같은 규칙)
    try { $b = [Convert]::FromBase64String($B64.Trim()) } catch { return $null }
    if ($b.Length -ne 72 -or [Text.Encoding]::ASCII.GetString($b, 0, 4) -ne 'ECS1') { return $null }
    return @{ id = (Get-BytesSha256Hex $b).Substring(0, 16); key = $B64.Trim() }
}

function Read-TrustStore {
    if (Test-Path -LiteralPath $TrustFile) {
        $t = ConvertFrom-JsonBytes ([IO.File]::ReadAllBytes($TrustFile))
        return @{ seq = [long](Get-Field $t 'seq' 0); last = [string](Get-Field $t 'last' '')
            keys = @(Get-Field $t 'keys' @() | ForEach-Object { @{ id = [string]$_['id']; key = [string]$_['key'] } })
            revoked = @(Get-Field $t 'revoked' @() | ForEach-Object { @{ id = [string]$_['id']; key = [string]$_['key'] } })
            source = 'trust.json' }
    }
    if (-not (Test-Path -LiteralPath $PubKeyFile)) {
        Complete-Action 11 "공개키 파일이 없습니다: $PubKeyFile (baro apply-kit으로 만든 키트를 쓰세요)"
    }
    $keys = @()
    foreach ($line in [IO.File]::ReadAllLines($PubKeyFile)) {
        if (-not $line.Trim()) { continue }
        $k = ConvertFrom-KeyBlob $line
        if (-not $k) { Complete-Action 11 "공개키 파일 형식이 잘못됐습니다: $PubKeyFile" }
        if (-not ($keys | Where-Object { $_.id -eq $k.id })) { $keys += $k }
    }
    if ($keys.Count -eq 0) { Complete-Action 11 "공개키 파일이 비어 있습니다: $PubKeyFile" }
    return @{ seq = 0; last = ''; keys = $keys; revoked = @(); source = 'kit' }
}

function Get-Trust { if (-not $script:Trust) { $script:Trust = Read-TrustStore }; return $script:Trust }

function Save-TrustStore($T) {
    $dir = Split-Path -Parent $TrustFile
    if (-not (Test-Path -LiteralPath $dir)) { [void][IO.Directory]::CreateDirectory($dir) }
    $doc = [ordered]@{ schema_version = 1; seq = $T.seq; last = $T.last
        keys = @($T.keys | ForEach-Object { [ordered]@{ id = $_.id; key = $_.key } })
        revoked = @($T.revoked | ForEach-Object { [ordered]@{ id = $_.id; key = $_.key } }) }
    Set-FileAtomic $TrustFile (ConvertTo-Json -InputObject $doc -Depth 5)
    $T.source = 'trust.json'
    $script:Trust = $T
}

function Test-SignatureWith([string]$KeyB64, [byte[]]$Data, [string]$SigB64) {
    try {
        $blob = [Convert]::FromBase64String($KeyB64)
        $sig = [Convert]::FromBase64String($SigB64.Trim())
    } catch { return $false }
    if ($sig.Length -ne 64) { return $false }
    $key = [Security.Cryptography.CngKey]::Import($blob, [Security.Cryptography.CngKeyBlobFormat]::EccPublicBlob)
    $ecdsa = New-Object Security.Cryptography.ECDsaCng($key)
    try {
        $ecdsa.HashAlgorithm = [Security.Cryptography.CngAlgorithm]::Sha256
        return $ecdsa.VerifyData($Data, $sig)
    } finally { $ecdsa.Dispose(); $key.Dispose() }
}

function Find-Signer([byte[]]$Data, [string]$SigB64) {
    # 서명을 검증한 신뢰 키의 ID. 없으면 $null
    foreach ($k in (Get-Trust).keys) { if (Test-SignatureWith $k.key $Data $SigB64) { return $k.id } }
    return $null
}

function Find-RevokedSigner([byte[]]$Data, [string]$SigB64) {
    foreach ($k in (Get-Trust).revoked) { if (Test-SignatureWith $k.key $Data $SigB64) { return $k.id } }
    return $null
}

function Get-SignatureFailure([byte[]]$Data, [string]$SigB64, [string]$What) {
    $rev = Find-RevokedSigner $Data $SigB64
    if ($rev) { return "$What 폐기된 키($rev)로 서명돼 있습니다." }
    return "$What 이 장비가 믿는 키로 서명되지 않았습니다(신뢰 키: $(((Get-Trust).keys | ForEach-Object id) -join ', '))."
}

function Invoke-TrustStatement([byte[]]$EnvBytes, [string]$AppId, [bool]$Strict) {
    # 신뢰 키 변경 문서를 검증하고 적용한다. 반환: 결과 설명. 거부하면 Complete-Action으로 종료.
    # $Strict가 아니면(패키지에 들어 있는 문서) 이미 지난 순번은 경고만 하고 넘어간다.
    try {
        $envl = ConvertFrom-JsonBytes $EnvBytes
        $payload = [Convert]::FromBase64String([string](Get-Field $envl 'payload' ''))
        $sig = [string](Get-Field $envl 'signature' '')
    } catch { Complete-Action 18 "신뢰 키 변경 문서 형식이 잘못됐습니다: $($_.Exception.Message)" }
    if ([string](Get-Field $envl 'type' '') -ne 'baro-trust') { Complete-Action 18 '신뢰 키 변경 문서가 아닙니다(type).' }
    $signer = Find-Signer $payload $sig
    if (-not $signer) { Complete-Action 11 (Get-SignatureFailure $payload $sig '신뢰 키 변경 문서가') }
    $st = ConvertFrom-JsonBytes $payload
    if ([string](Get-Field $st 'type' '') -ne 'baro-trust' -or [int](Get-Field $st 'schema_version' 0) -ne 1) {
        Complete-Action 18 '신뢰 키 변경 문서의 형식 버전을 지원하지 않습니다.'
    }
    $scope = [string](Get-Field $st 'app_id' '')
    if ($scope -ne '*' -and $AppId -and $scope -ne $AppId) { Complete-Action 18 "다른 앱용 신뢰 키 변경 문서입니다(문서: $scope, 앱: $AppId)." }
    $T = Get-Trust
    $seq = [long](Get-Field $st 'seq' 0)
    $pSha = Get-BytesSha256Hex $payload
    if ($seq -le $T.seq) {
        if ($seq -eq $T.seq -and $pSha -eq $T.last) { return "신뢰 키 변경 seq $seq 은 이미 적용돼 있습니다." }
        $msg = "지난 신뢰 키 변경 문서입니다(seq $seq, 장비 seq $($T.seq)). 적용하지 않았습니다."
        if ($Strict) { Complete-Action 18 $msg }
        Add-Warning $msg
        return $msg
    }
    $keys = [Collections.ArrayList]@($T.keys)
    $revoked = [Collections.ArrayList]@($T.revoked)
    $added = @(); $removed = @()
    foreach ($a in @(Get-Field $st 'add' @())) {
        $k = ConvertFrom-KeyBlob ([string](Get-Field $a 'key' ''))
        if (-not $k -or $k.id -ne [string](Get-Field $a 'id' '')) { Complete-Action 18 '추가할 키의 형식 또는 ID가 잘못됐습니다.' }
        if ($revoked | Where-Object { $_.id -eq $k.id }) { Complete-Action 18 "폐기된 키($($k.id))는 다시 추가할 수 없습니다." }
        if (-not ($keys | Where-Object { $_.id -eq $k.id })) { [void]$keys.Add($k); $added += $k.id }
    }
    foreach ($rid in @(Get-Field $st 'revoke' @())) {
        $hit = $keys | Where-Object { $_.id -eq [string]$rid } | Select-Object -First 1
        if ($hit) { $keys.Remove($hit); [void]$revoked.Add($hit); $removed += $hit.id }
        elseif (-not ($revoked | Where-Object { $_.id -eq [string]$rid })) { Add-Warning "폐기 대상 키 $rid 는 이 장비에 없습니다." }
    }
    if ($keys.Count -eq 0) { Complete-Action 18 '모든 신뢰 키를 폐기하는 변경은 거부합니다(장비가 어떤 업데이트도 받을 수 없게 됨).' }
    Save-TrustStore @{ seq = $seq; last = $pSha; keys = @($keys); revoked = @($revoked) }
    $Result['trust_change'] = [ordered]@{ seq = $seq; signer = $signer; added = $added; revoked = $removed }
    return "신뢰 키 변경 seq $seq 적용(서명 $signer, 추가 [$($added -join ', ')], 폐기 [$($removed -join ', ')])."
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
        $p = $null
        try { $p = ConvertFrom-JsonBytes ([IO.File]::ReadAllBytes($PendingFile)) } catch { }
        $from = [string](Get-Field $p 'from' '')
        $to = [string](Get-Field $p 'to' '')
        # from은 그대로 current.txt가 된다: 버전 형식이고 실제로 있는 버전 폴더여야 한다
        foreach ($v in @($from, $to)) {
            if ($v -and $v -notmatch $VersionPattern) {
                Complete-Action 17 "pending.json 값이 버전 형식이 아닙니다. 변조됐을 수 있어 복구하지 않았습니다. 확인 후 지우세요: $PendingFile"
            }
        }
        if ($from -and -not (Test-Path -LiteralPath (Join-Path $Releases "$from\manifest.json"))) {
            Complete-Action 17 "pending.json이 가리키는 이전 버전($from)이 장비에 없어 복구하지 않았습니다. 확인 후 지우세요: $PendingFile"
        }
        if ($from) { Set-FileAtomic $CurrentFile $from; $acts += "미완료 전환 → $from 으로 복구" }
        Remove-Item -LiteralPath $PendingFile -Force
    }
    if (Test-Path -LiteralPath $Releases) {
        Get-ChildItem -LiteralPath $Releases -Directory | Where-Object { $_.Name -like '*.staging' -or $_.Name -like '*.deleting' } | ForEach-Object {
            try { Remove-Item -LiteralPath $_.FullName -Recurse -Force; $acts += "정리 $($_.Name)" } catch { }
        }
    }
    $incoming = Join-Path $Root 'baro\incoming'   # 자동 업데이트가 받다 만 파일(받은 것은 적용 창까지 둔다)
    if (Test-Path -LiteralPath $incoming) {
        Get-ChildItem -LiteralPath $incoming -File -Filter '*.part' | ForEach-Object {
            try { Remove-Item -LiteralPath $_.FullName -Force; $acts += "받다 만 파일 정리 $($_.Name)" } catch { }
        }
    }
    Get-ChildItem -LiteralPath $Root -File -Filter '*.tmp' -ErrorAction SilentlyContinue | ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Force; $acts += "임시 파일 정리 $($_.Name)"
    }
    return , $acts
}

function ConvertTo-VersionKey([string]$V) {
    # 1.2 = 1.2.0 = 1.2.0.0 (PEP 440처럼 뒤의 0은 같은 버전). [version]만 쓰면 1.2 < 1.2.0으로 본다.
    $p = @($V.Split('.') | ForEach-Object { [int]$_ })
    while ($p.Count -lt 4) { $p += 0 }
    return New-Object Version($p[0], $p[1], $p[2], $p[3])
}

function Get-Releases {
    # 완전한(manifest.json이 있는) 버전 폴더를 버전 내림차순으로
    if (-not (Test-Path -LiteralPath $Releases)) { return @() }
    $list = foreach ($d in (Get-ChildItem -LiteralPath $Releases -Directory)) {
        if ($d.Name -match $VersionPattern -and (Test-Path -LiteralPath (Join-Path $d.FullName 'manifest.json'))) {
            [pscustomobject]@{ Version = $d.Name; Path = $d.FullName; Sort = ConvertTo-VersionKey $d.Name }
        }
    }
    return @($list | Sort-Object Sort -Descending)
}

# ---------------------------------------------------------------- 폴더 권한
# 관리자가 apply할 때 실행·검증하는 파일(키트, 앱 루트, 신뢰 저장소, 스테이징)을 일반 사용자가 바꿀 수 있으면
# 권한 상승 통로가 된다. C:\ 바로 아래 새 폴더는 기본으로 Authenticated Users가 수정할 수 있다.
# 쓰기 권한이 있어도 되는 계정: Administrators, SYSTEM, CREATOR OWNER, TrustedInstaller (+ 지금 실행 중인 계정)
$TrustedWriterSids = @('S-1-5-32-544', 'S-1-5-18', 'S-1-3-0', 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
$WriteRights = [int]([Security.AccessControl.FileSystemRights]'WriteData, AppendData, WriteExtendedAttributes, WriteAttributes, Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership') `
    -bor 0x40000000 -bor 0x10000000   # GENERIC_WRITE, GENERIC_ALL (상속 전용 항목에 이 형태로 남는다)

function Test-IsAdmin {
    $p = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-OtherWriters([string]$Path) {
    # 관리자 계열·지금 실행 계정 외의 계정(Users, Authenticated Users, 개별 사용자 등) 중 쓰기 계열 허용 항목이 있는 것(이름).
    # 하위에만 상속되는 항목도 센다(그 폴더 아래 파일을 바꿀 수 있으므로). 없으면 빈 배열.
    if (-not (Test-Path -LiteralPath $Path)) { return @() }
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    # FAT·exFAT(USB 등)처럼 권한이 없는 파일 시스템은 누구나 쓸 수 있다. 조회가 실패해도 작업을 멈추지 않고 '쓰기 가능'으로 본다.
    try {
        $fmt = (New-Object IO.DriveInfo([IO.Path]::GetPathRoot([IO.Path]::GetFullPath($Path)))).DriveFormat
        if ($fmt -and $fmt -notmatch '^(NTFS|ReFS)$') { return @("(모든 사용자: $fmt)") }
    } catch { }   # UNC 경로 등은 아래 ACL 조회로
    try { $acl = Get-Acl -LiteralPath $Path } catch { return @("(권한 조회 실패: $($_.Exception.Message))") }
    if (-not $acl -or -not $acl.Access) { return @('(권한 목록 없음)') }
    $out = @()
    # 소유자는 권한 목록을 바꿀 수 있다(WRITE_DAC) → 신뢰 계정이 아닌 소유자는 쓰기 가능으로 본다.
    # OWNER RIGHTS(S-1-3-4) 항목은 그 소유자에게 주는 권한이므로 소유자로 바꿔 판단한다
    # (Python 3.13+가 Windows에서 만드는 임시 폴더 등에 붙는다).
    $owner = try { $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value } catch { '' }
    $ownerTrusted = ($TrustedWriterSids -contains $owner) -or ($owner -eq $me)
    if ($owner -and -not $ownerTrusted) { $out += "$($acl.Owner)(소유자)" }
    foreach ($a in $acl.Access) {
        if ([string]$a.AccessControlType -ne 'Allow') { continue }
        if (-not ([int]$a.FileSystemRights -band $WriteRights)) { continue }
        try { $sid = $a.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { $sid = [string]$a.IdentityReference }
        if ($sid -eq 'S-1-3-4' -and $ownerTrusted) { continue }
        if ($TrustedWriterSids -notcontains $sid -and $sid -ne $me) { $out += "$($a.IdentityReference)($($a.FileSystemRights))" }
    }
    return @($out | Sort-Object -Unique)
}

function Test-WritableByOthers([string]$Path) { return [bool]@(Get-OtherWriters $Path).Count }

function Get-OtherAllowMask([string]$Path) {
    # 신뢰 계정(관리자 계열·지금 실행 계정) 외 계정에 이 객체 자체에 적용되는 허용 권한(상속 전용 항목 제외)
    $acl = Get-Acl -LiteralPath $Path
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $owner = try { $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value } catch { [string]$acl.Owner }
    $ownerOk = ($TrustedWriterSids -contains $owner -or $owner -eq $me)
    $mask = 0
    foreach ($a in $acl.Access) {
        if ([string]$a.AccessControlType -ne 'Allow') { continue }
        if (([int]$a.PropagationFlags -band [int][Security.AccessControl.PropagationFlags]::InheritOnly) -ne 0) { continue }
        try { $sid = $a.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { $sid = [string]$a.IdentityReference }
        if ($sid -eq 'S-1-3-4' -and $ownerOk) { continue }   # OWNER RIGHTS = 소유자(신뢰 계정이면 문제 없음)
        if ($TrustedWriterSids -notcontains $sid -and $sid -ne $me) { $mask = $mask -bor [int]$a.FileSystemRights }
    }
    return @{ mask = $mask; owner_ok = $ownerOk }
}

function Find-RenamableAncestor([string]$Path, [switch]$SkipSelf) {
    # -SkipSelf: 루트 자체의 권한은 보지 않는다(곧 강화할 때). 루트를 부모에서 지울 수 있는지는 본다.
    # 루트부터 드라이브 바로 아래까지, 다른 계정이 이름을 바꾸거나 지울 수 있는 폴더(=같은 경로에 가짜 트리를 만들 수 있음).
    # DELETE(0x10000)·DELETE_CHILD(부모, 0x40)·GENERIC_ALL, 또는 그 권한을 스스로 줄 수 있는 WRITE_DAC(0x40000)·
    # WRITE_OWNER(0x80000), 또는 관리자 계열이 아닌 소유자(권한을 바꿀 수 있음). 없으면 $null
    $cur = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    $driveRoot = [IO.Path]::GetPathRoot($cur).TrimEnd('\')
    $first = $true
    while ($cur -and $cur -ne $driveRoot) {
        $parent = [IO.Path]::GetDirectoryName($cur)
        if (-not ($first -and $SkipSelf) -and (Test-Path -LiteralPath $cur)) {
            $self = Get-OtherAllowMask $cur
            if (($self.mask -band (0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000)) -or -not $self.owner_ok) { return $cur }
        }
        if ($parent -and (Test-Path -LiteralPath $parent)) {
            $p = Get-OtherAllowMask $parent
            if (($p.mask -band (0x40 -bor 0x40000 -bor 0x80000 -bor 0x10000000)) -or -not $p.owner_ok) { return $cur }
        }
        $cur = $parent.TrimEnd('\')
        $first = $false
    }
    return $null
}

function Test-UnderUserProfile([string]$Path) {
    $profiles = [IO.Path]::GetFullPath((Join-Path $env:SystemDrive 'Users')).TrimEnd('\') + '\'
    return ($Path + '\').StartsWith($profiles, [StringComparison]::OrdinalIgnoreCase)
}

function Invoke-IcaclsChecked([string[]]$IcaclsArgs) {
    $out = & icacls.exe @IcaclsArgs 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) { Complete-Action 20 "권한 설정 실패(icacls $($IcaclsArgs -join ' ')): $out" }
}

function Remove-OtherAces([string]$Path, [string[]]$AllowedSids) {
    # /inheritance:r은 상속 항목만, /grant:r은 지정한 계정 항목만 바꾼다. 그 밖에 직접 걸린 허용 항목
    # (예: 누군가 루트에 준 Authenticated Users 수정)은 남아서 하위로 다시 상속된다 → 허용 목록 밖은 모두 지운다.
    $acl = Get-Acl -LiteralPath $Path
    $sids = @($acl.Access | Where-Object { -not $_.IsInherited -and [string]$_.AccessControlType -eq 'Allow' } | ForEach-Object {
            try { $_.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { [string]$_.IdentityReference }
        } | Where-Object { $_ -and $AllowedSids -notcontains $_ } | Sort-Object -Unique)
    foreach ($s in $sids) {
        $id = if ($s -like 'S-1-*') { "*$s" } else { $s }
        Invoke-IcaclsChecked @($Path, '/remove:g', $id, '/Q')
    }
}

function Assert-NoReparsePoints([string[]]$PrivateDirs) {
    # icacls에 경로로 직접 넘기는 것(루트, 루트 바로 아래, 다른 계정이 쓰는 폴더 바로 아래)이 junction·심볼릭 링크면
    # icacls가 링크 대상의 권한을 바꾼다(/T 재귀는 링크 안으로 들어가지 않지만, 인자로 준 링크는 따라간다. 실측).
    # 권한이 풀려 있던 루트에 다른 계정이 심어 둔 링크일 수 있으므로 건너뛰지 않고 멈춘다.
    $items = @(Get-Item -LiteralPath $Root -Force) + @(Get-ChildItem -LiteralPath $Root -Force)
    foreach ($d in $PrivateDirs) {
        $p = Join-Path $Root $d
        if ((Test-Path -LiteralPath $p) -and -not ((Get-Item -LiteralPath $p -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { $items += @(Get-ChildItem -LiteralPath $p -Force) }
    }
    $links = @($items | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint } | ForEach-Object FullName)
    if ($links.Count) {
        Complete-Action 20 ("앱 루트 안에 링크(junction·심볼릭 링크)가 있어 권한을 강화하지 않았습니다: $($links -join ', '). " +
            "권한을 강화하면 링크 대상의 권한이 바뀝니다. 링크를 지운 뒤(rmdir <경로> — 링크만 지워지고 대상은 남음) 다시 실행하세요.")
    }
}

function Protect-AppRoot {
    # install·apply·rollback의 맨 처음(복구·current.txt 읽기보다 먼저). 권한이 이미 막혀 있으면 아무것도 하지 않는다.
    $isAdmin = Test-IsAdmin
    if (Test-UnderUserProfile $Root) {
        # 그 사용자의 앱으로 보고 건드리지 않는다. 다만 관리자가 남의 프로필 아래 루트를 다루면 알린다.
        $own = $env:USERPROFILE -and ($Root + '\').StartsWith([IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)
        if ($isAdmin -and -not $own) {
            Add-Warning "다른 사용자 프로필 아래의 앱 루트($Root)입니다. 그 사용자가 바꿔 둔 파일을 관리자 권한으로 헬스체크·실행하게 됩니다. C:\apps\<앱>처럼 프로필 밖에 두세요."
        }
        return
    }
    try { $fmt = (New-Object IO.DriveInfo([IO.Path]::GetPathRoot($Root))).DriveFormat } catch { $fmt = '' }
    if ($fmt -and $fmt -notmatch '^(NTFS|ReFS)$') {
        Add-Warning "앱 루트가 권한을 지원하지 않는 파일 시스템($fmt)에 있어 보호할 수 없습니다. 누구나 앱 파일을 바꿀 수 있습니다. NTFS 드라이브에 설치하세요."
        return
    }
    if ($isAdmin) {
        $anc = Find-RenamableAncestor $Root -SkipSelf
        if ($anc) {
            Add-Warning "다른 계정이 '$anc' 폴더의 이름을 바꾸거나 지울 수 있습니다. 그러면 같은 경로에 가짜 앱 폴더를 만들어 관리자가 실행하게 할 수 있습니다. 앱 루트를 C:\Program Files\<앱>이나 C:\ProgramData\<앱>처럼 일반 사용자가 이름을 바꿀 수 없는 곳에 두세요."
        }
    }
    # 서비스 루트의 logs·run은 서비스 계정이 쓰므로 검사하지 않는다. GUI 루트는 logs·run도 관리자만 쓴다(사용자는 data만).
    $check = @($Root, $Releases, (Join-Path $Root 'baro'))
    if (-not (Test-ServiceRoot)) { $check += @((Join-Path $Root 'logs'), (Join-Path $Root 'run')) }
    if (-not @($check | Where-Object { Test-WritableByOthers $_ }).Count) { return }
    if (Test-ServiceRoot) {
        # service install은 항상 권한을 강화한다. 그런데 다른 계정이 쓸 수 있다면 권한이 풀렸거나
        # baro\service.json이 가짜다(0.2.1 이전 GUI 루트는 이 파일도 일반 사용자가 쓸 수 있었다). 건너뛰지 않고 멈춘다.
        Complete-Action 17 "서비스가 등록된 것으로 보이는 루트인데 다른 계정이 수정할 수 있습니다. 관리자 PowerShell에서 'service install'을 다시 실행해 권한을 강화하세요. 서비스를 쓰지 않는다면 $(Join-Path $Root 'baro\service.json')을 확인하세요."
    }
    if (-not $isAdmin) {
        Add-Warning "앱 루트($Root)를 일반 사용자가 수정할 수 있습니다. 관리자가 나중에 apply하면 바뀐 파일이 관리자 권한으로 실행될 수 있습니다. 관리자 PowerShell에서 실행하면 baro가 권한을 강화합니다."
        return
    }
    $existing = Test-Path -LiteralPath $CurrentFile
    # GUI 앱은 로그인한 사용자 계정으로 돈다: 앱 파일은 읽기·실행만, data만 수정 가능.
    # logs·run은 관리자·SYSTEM이 쓰므로 사용자가 쓸 수 있으면 junction으로 그 쓰기를 다른 파일로 돌릴 수 있다 → 읽기만.
    $admins = '*S-1-5-32-544'; $system = '*S-1-5-18'; $users = '*S-1-5-32-545'
    foreach ($d in 'logs', 'run') { [void][IO.Directory]::CreateDirectory((Join-Path $Root $d)) }
    $private = @('data')
    foreach ($d in $private) { [void][IO.Directory]::CreateDirectory((Join-Path $Root $d)) }
    Assert-NoReparsePoints $private
    Invoke-IcaclsChecked @($Root, '/setowner', $admins, '/T', '/C', '/Q')
    Invoke-IcaclsChecked @($Root, '/inheritance:r', '/grant:r', "${admins}:(OI)(CI)F", "${system}:(OI)(CI)F", "${users}:(OI)(CI)RX", '/Q')
    $allowed = @('S-1-5-32-544', 'S-1-5-18', 'S-1-5-32-545')
    Remove-OtherAces $Root $allowed
    foreach ($item in Get-ChildItem -LiteralPath $Root -Force) {
        if ($private -contains $item.Name) { continue }
        Invoke-IcaclsChecked @($item.FullName, '/reset', '/T', '/C', '/Q')
    }
    foreach ($d in $private) {
        $p = Join-Path $Root $d
        Invoke-IcaclsChecked @($p, '/inheritance:r', '/grant:r', "${admins}:(OI)(CI)F", "${system}:(OI)(CI)F", "${users}:(OI)(CI)M", '/Q')
        Remove-OtherAces $p $allowed
        Get-ChildItem -LiteralPath $p -Force | ForEach-Object { Invoke-IcaclsChecked @($_.FullName, '/reset', '/T', '/C', '/Q') }
    }
    $Result['acl'] = '앱 루트 권한 강화(관리자·SYSTEM 전체, 사용자 읽기·실행, data만 사용자 수정)'
    if ($existing) { Test-StateAfterHarden }
}

function Get-KitKeyIds {
    if (-not (Test-Path -LiteralPath $PubKeyFile)) { return @() }
    return @([IO.File]::ReadAllLines($PubKeyFile) | Where-Object { $_.Trim() } | ForEach-Object { (ConvertFrom-KeyBlob $_).id } | Where-Object { $_ })
}

function Test-StateAfterHarden {
    # 방금 권한을 강화했다 = 그 전까지 다른 계정이 이 루트를 바꿀 수 있었다. 그 사이 바뀌었을 수 있는 것을 믿지 않는다.
    # 1) 신뢰 키: 키트에 없는 키가 trust.json에 있으면 멈춘다(그 키로 재서명한 버전은 아래 무결성 검사도 통과하므로).
    if (Test-Path -LiteralPath $TrustFile) {
        $kit = Get-KitKeyIds
        $extra = @((Get-Trust).keys | ForEach-Object { $_.id } | Where-Object { $kit -notcontains $_ })
        if ($extra.Count) {
            $msg = "trust.json에 키트에 없는 신뢰 키가 있습니다: $($extra -join ', '). 권한을 강화하기 전에는 다른 계정이 이 파일을 바꿀 수 있었습니다."
            if (-not $Force) { Complete-Action 18 "$msg baro trust로 적용한 정상 키 교체가 맞으면 -Force로 다시 실행하세요. 아니면 앱 루트를 지우고 다시 install하세요." }
            Add-Warning "$msg -Force로 계속했습니다."
        }
    }
    # 2) 모든 버전 폴더: 서명·해시·추가 파일
    foreach ($r in (Get-Releases)) {
        $script:IntegrityNote = ''
        $c = Test-ReleaseIntegrity $r.Path
        if ($c -ne 0) {
            Complete-Action $c "권한을 강화하기 전 상태를 검사했더니 $($r.Version) 이(가) 매니페스트와 다릅니다(그동안 다른 계정이 쓸 수 있었음). $script:IntegrityNote 앱 루트를 지우고 다시 install하세요."
        }
    }
    # 3) 루트의 cmd와 키트 사본은 매니페스트 밖이라 다시 쓴다
    Write-RootLauncher
    $Result['acl'] += ' / 강화 전 상태 검사 통과(신뢰 키, 모든 버전 폴더), 루트 스크립트 다시 씀'
}

function Test-KitWritable {
    # 관리자 실행인데 키트(이 스크립트)를 일반 사용자가 바꿀 수 있으면 경고
    if (-not (Test-IsAdmin)) { return }
    $kit = @($PSScriptRoot) + @(Get-ChildItem -LiteralPath $PSScriptRoot -File -Force | ForEach-Object FullName)
    if (@($kit | Where-Object { Test-WritableByOthers $_ }).Count) {
        $w = "키트 폴더($PSScriptRoot)를 일반 사용자가 수정할 수 있습니다. 관리자로 실행하는 스크립트가 바꿔치기될 수 있으니 관리자만 쓸 수 있는 곳(예: C:\Program Files\baro-kit)에 두세요."
        if ($Action -eq 'install') { $w += ' 특히 install은 키트의 공개키를 신뢰의 출발점으로 삼으니, 결과의 신뢰 키 ID를 빌드 PC에서 만든 키트 README의 ID와 맞춰 보세요.' }
        Add-Warning $w
    }
}

function Test-ReleaseIntegrity([string]$Dir) {
    # 매니페스트 서명 + 모든 파일 해시. 반환: 0 정상 / 10 해시 / 11 서명
    $mPath = Join-Path $Dir 'manifest.json'
    $sPath = Join-Path $Dir 'manifest.sig'
    if (-not (Test-Path -LiteralPath $mPath) -or -not (Test-Path -LiteralPath $sPath)) { return 11 }
    $mBytes = [IO.File]::ReadAllBytes($mPath)
    $sig = [IO.File]::ReadAllText($sPath)
    if (-not (Find-Signer $mBytes $sig)) {
        $script:IntegrityNote = Get-SignatureFailure $mBytes $sig '매니페스트가'
        return 11
    }
    $m = ConvertFrom-JsonBytes $mBytes
    $listed = @{}
    foreach ($rel in $m['files'].Keys) {
        $p = Join-Path $Dir ($rel -replace '/', '\')
        if (-not (Test-Path -LiteralPath $p)) { $script:IntegrityNote = "파일 없음: $rel"; return 10 }
        if ((Get-FileSha256 $p) -ne ([string]$m['files'][$rel]).ToLowerInvariant()) { $script:IntegrityNote = "해시 불일치: $rel"; return 10 }
        $listed[$rel.ToLowerInvariant()] = $true
    }
    # 매니페스트에 없는 파일도 변조다: site-packages의 .pth 한 줄, runtime\의 DLL은 실행 때 그대로 쓰인다.
    $full = [IO.Path]::GetFullPath($Dir).TrimEnd('\')
    $base = $full.Length + 1
    foreach ($f in [IO.Directory]::EnumerateFiles($full, '*', [IO.SearchOption]::AllDirectories)) {   # 숨김·시스템 파일 포함
        $rel = $f.Substring($base).Replace('\', '/')
        if ($rel -eq 'manifest.json' -or $rel -eq 'manifest.sig') { continue }
        if (-not $listed.ContainsKey($rel.ToLowerInvariant())) { $script:IntegrityNote = "매니페스트에 없는 파일: $rel"; return 10 }
    }
    return 0
}

# ---------------------------------------------------------------- 패키지

function Read-EntryBounded($Entry, [long]$MaxBytes) {
    # zip 항목을 최대 MaxBytes까지만 푼다. 헤더의 크기(Length)는 믿지 않는다(작게 적고 크게 풀리는 zip). 넘으면 $null.
    if ($Entry.Length -gt $MaxBytes) { return $null }
    $ms = New-Object IO.MemoryStream; $s = $Entry.Open(); $buf = New-Object byte[] 65536
    try {
        while (($n = $s.Read($buf, 0, $buf.Length)) -gt 0) {
            if ($ms.Length + $n -gt $MaxBytes) { return $null }
            $ms.Write($buf, 0, $n)
        }
    } finally { $s.Dispose() }
    return , $ms.ToArray()
}

function Read-ZipEntryBytes($Zip, [string]$Name, [long]$MaxBytes = 64MB) {
    # 서명 확인 전에 메모리로 읽는 항목이라 크기 상한을 둔다(공유 폴더·USB에서 온 패키지 포함)
    $e = $Zip.GetEntry($Name)
    if (-not $e) { return $null }
    $b = Read-EntryBounded $e $MaxBytes
    if ($null -eq $b) { $Zip.Dispose(); Complete-Action 14 "패키지 항목이 너무 큽니다: $Name (상한 $MaxBytes 바이트)" }
    return , $b
}

function Open-VerifiedPackage([string]$InstalledAppId) {
    # 서명·항목·버전 검사를 통과한 패키지 정보를 돌려준다. 실패하면 Complete-Action으로 종료.
    if (-not $Package) { Complete-Action 2 '-Package(업데이트 zip)가 필요합니다.' }
    if (-not (Test-Path -LiteralPath $Package)) { Complete-Action 2 "패키지가 없습니다: $Package" }
    $zip = [IO.Compression.ZipFile]::OpenRead([IO.Path]::GetFullPath($Package))
    $mBytes = Read-ZipEntryBytes $zip 'manifest.json'
    $sBytes = Read-ZipEntryBytes $zip 'manifest.sig' 64KB
    if (-not $mBytes -or -not $sBytes) { $zip.Dispose(); Complete-Action 11 '패키지에 manifest.json 또는 manifest.sig가 없습니다(서명되지 않은 패키지).' }
    $sig = [Text.Encoding]::ASCII.GetString($sBytes)
    # 패키지에 신뢰 키 변경 문서가 있으면 먼저 적용한다(새 키로 서명한 패키지를 이 한 번으로 받을 수 있게).
    $tBytes = Read-ZipEntryBytes $zip $TrustEntry 1MB
    if ($tBytes) {
        $ctxApp = $InstalledAppId
        if (-not $ctxApp) { try { $ctxApp = [string](Get-Field (ConvertFrom-JsonBytes $mBytes) 'app_id' '') } catch { } }
        Add-Warning (Invoke-TrustStatement $tBytes $ctxApp $false)
    }
    $signer = Find-Signer $mBytes $sig
    if (-not $signer) { $msg = Get-SignatureFailure $mBytes $sig '패키지가'; $zip.Dispose(); Complete-Action 11 "서명 검증 실패: $msg" }
    $Result['signer'] = $signer
    $m = ConvertFrom-JsonBytes $mBytes
    $ver = [string](Get-Field $m 'version' '')
    if ($ver -notmatch $VersionPattern) { $zip.Dispose(); Complete-Action 2 "패키지 버전 형식이 잘못됐습니다: $ver" }
    $files = $m['files']
    foreach ($e in $zip.Entries) {
        if ($e.FullName -eq 'manifest.json' -or $e.FullName -eq 'manifest.sig' -or $e.FullName -eq $TrustEntry) { continue }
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

function Get-PyFlags([string]$Dir) {
    # [tool.baro] utf8_mode: 번들 python 실행 옵션. 서명된 app\__baro_pyflags__.txt에서 허용한 값만 쓴다.
    $f = Join-Path $Dir 'app\__baro_pyflags__.txt'
    if ((Test-Path -LiteralPath $f) -and ([IO.File]::ReadAllText($f).Trim() -eq '-X utf8')) { return '-X utf8 ' }
    return ''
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
    $psi.Arguments = (Get-PyFlags $Dir) + '-B -c "' + $code + '"'
    $psi.WorkingDirectory = $Dir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    foreach ($k in @($psi.EnvironmentVariables.Keys)) { if ($k -like 'PYTHON*') { $psi.EnvironmentVariables.Remove($k) } }
    $psi.EnvironmentVariables['BARO_HEALTHCHECK'] = '1'
    # 헬스체크는 관리자(또는 SYSTEM) 권한으로 돈다. data\는 GUI 루트면 일반 사용자, 서비스 루트면 서비스 계정이
    # 쓸 수 있으므로, 그 데이터(설정·pickle·DB 등)를 높은 권한으로 읽지 않게 항상 빈 폴더를 준다.
    # 실제 data\를 붙인 확인은 서비스의 health_url(서비스 계정으로 실행)이 한다. 앱은 BARO_HEALTHCHECK=1이면
    # 데이터 없이도 import·call이 되게 만든다(baro build의 import 확인도 데이터 없이 한다).
    $hcData = Join-Path $Root 'baro\hc-data'
    if (Test-Path -LiteralPath $hcData) { Remove-Item -LiteralPath $hcData -Recurse -Force }
    [void][IO.Directory]::CreateDirectory($hcData)
    $psi.EnvironmentVariables['BARO_DATA'] = $hcData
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

function Test-ServiceRoot {
    # 이 루트에 서비스가 등록돼 있는지(baro-service.ps1이 있을 때만 판단)
    if (-not (Get-Command Test-ServiceInstalled -ErrorAction SilentlyContinue)) { return $false }
    return (Test-ServiceInstalled)
}

function Remove-OldReleasesSafe([string[]]$Protect) {
    # 예약 작업(학습)이 옛 버전으로 돌고 있으면 그 폴더를 잡고 있으므로 정리를 미룬다
    if ((Get-Command Test-JobRunning -ErrorAction SilentlyContinue) -and (Test-JobRunning)) {
        Add-Warning '예약 작업이 실행 중이라 이전 버전 정리를 다음 apply로 미뤘습니다.'
        return
    }
    Remove-OldReleases $Protect
}

function Remove-OldReleases([string[]]$Protect) {
    $all = Get-Releases
    $kept = 0
    foreach ($r in $all) {
        if ($Protect -contains $r.Version) { continue }
        $kept++
        if ($kept -le [Math]::Max(0, $Keep - $Protect.Count)) { continue }
        # 그 버전으로 앱이 떠 있으면 지우지 않는다. 바로 지우면 잠기지 않은 .py·데이터만 지워지고 DLL만 남는다.
        $live = @(Get-AppProcesses $r.Version)
        if ($live.Count) { Add-Warning "이전 버전 $($r.Version)이(가) 실행 중이라(PID $(($live | ForEach-Object ProcessId) -join ', ')) 지우지 않았습니다. 앱을 다시 시작하면 다음 apply 때 정리됩니다."; continue }
        # 다른 세션·권한 때문에 프로세스가 안 보여도: 폴더 이름 바꾸기는 안의 파일이 열려 있으면 실패한다 → 먼저 이름을 바꿔 본다
        $trash = "$($r.Path).deleting"
        try { [IO.Directory]::Move($r.Path, $trash) }
        catch { Add-Warning "이전 버전 $($r.Version) 폴더가 사용 중이라 지우지 않았습니다."; continue }
        try { Remove-Item -LiteralPath $trash -Recurse -Force }
        catch { Add-Warning "이전 버전 $($r.Version) 폴더를 다 지우지 못했습니다($trash). 다음 apply 때 다시 정리합니다." }
    }
}

function Write-RootLauncher {
    $kit = Join-Path $Root 'baro'
    if (-not (Test-Path -LiteralPath $kit)) { [void][IO.Directory]::CreateDirectory($kit) }
    $selfDir = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
    if ($selfDir -ne $kit) {
        Copy-Item -LiteralPath $PSCommandPath -Destination (Join-Path $kit 'baro-apply.ps1') -Force
        Copy-Item -LiteralPath $PubKeyFile -Destination (Join-Path $kit 'baro-pubkey.b64') -Force
        foreach ($f in 'baro-apply.cmd', 'baro-service.ps1', 'baro-update.ps1') {
            $src = Join-Path $PSScriptRoot $f
            if (Test-Path -LiteralPath $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $kit $f) -Force }
        }
    }
    Write-RootScripts
}

function Write-RootScripts {
    # 루트의 cmd들(설치·apply·rollback 때마다 다시 쓴다: 키트가 새 기능을 가져오면 기존 장비에도 반영).
    # cmd는 ASCII로 쓰므로 주석도 영어.
    $recover = 'if exist "%BARO_ROOT%pending.json" powershell -NoProfile -ExecutionPolicy Bypass -File "%BARO_ROOT%baro\baro-apply.ps1" recover -Root "%BARO_ROOT%." >nul 2>&1'
    $head = @('setlocal', 'set "BARO_ROOT=%~dp0"')   # 각 스크립트는 '@echo off', 'rem 설명' 다음에 이것
    # current.txt는 releases\<값>\ 경로가 된다. 숫자·점 외 문자, 점으로 시작, '..'이 있으면(예: ..\..\x) 실행하지 않는다.
    # findstr이 파일을 직접 읽으므로 값의 & | 같은 문자가 cmd 구문으로 해석되지 않는다.
    # (/x나 $는 줄바꿈 없이 끝나는 마지막 줄에서 맞지 않으므로 '허용 안 되는 것을 찾는' 식으로 쓴다)
    # (&&·|| 뒤 괄호 안의 exit /b는 cmd /c로 부르면 종료 코드를 잃으므로 줄을 나눠 if errorlevel로 쓴다)
    $ver = @('set "BARO_VER="', 'set /p BARO_VER=<"%BARO_ROOT%current.txt"',
        'findstr /r "[^0-9.] ^\. \.\." "%BARO_ROOT%current.txt" >nul',
        'if not errorlevel 1 (echo baro: current.txt is not a version number 1>&2& exit /b 17)',
        'if not defined BARO_VER exit /b 17')
    $rel = '%BARO_ROOT%releases\%BARO_VER%'
    $scripts = @{
        # 미완료 전환을 복구한 뒤 현재 버전 실행
        'launch.cmd' = @('@echo off', 'rem baro: recover an interrupted switch, then run the current version') + $head + @($recover) + $ver + @(
            "call `"$rel\launch.cmd`" %*")
        # 관리 명령: run.cmd <명령> [인자] / run.cmd -m <모듈> [인자]
        'run.cmd' = @('@echo off', 'rem baro: run a management command of the current version (run.cmd <command> [args] / run.cmd -m <module> [args])') + $head + @($recover) + $ver + @(
            'set "BARO_PYFLAGS="', "if exist `"$rel\app\__baro_pyflags__.txt`" set /p BARO_PYFLAGS=<`"$rel\app\__baro_pyflags__.txt`"",
            "`"$rel\runtime\python.exe`" %BARO_PYFLAGS% -B `"$rel\app\__baro_cmd__.py`" %*", 'exit /b %ERRORLEVEL%')
        # 작업 스케줄러가 부르는 서비스 호스트. 복구는 하지 않는다(서비스 계정은 루트에 쓸 수 없음).
        'launch-service.cmd' = @('@echo off', 'rem baro: service host started by Task Scheduler (no recovery: the service account cannot write the root)') + $head + @(
            'set "BARO_WATCH_PARENT=1"') + $ver + @("`"$rel\runtime\python.exe`" -B `"$rel\app\__baro_service__.py`" serve", 'exit /b %ERRORLEVEL%')
        'launch-job.cmd' = @('@echo off', 'rem baro: scheduled job started by Task Scheduler (one run per trigger)') + $head + @(
            'set "BARO_WATCH_PARENT=1"') + $ver + @("`"$rel\runtime\python.exe`" -B `"$rel\app\__baro_service__.py`" once", 'exit /b %ERRORLEVEL%')
    }
    foreach ($name in $scripts.Keys) {
        [IO.File]::WriteAllText((Join-Path $Root $name), (($scripts[$name] -join "`r`n") + "`r`n"), [Text.Encoding]::ASCII)
    }
    foreach ($d in 'data', 'logs', 'run') { [void][IO.Directory]::CreateDirectory((Join-Path $Root $d)) }
}

# ---------------------------------------------------------------- 재시작(-Restart)

function Get-AppProcesses([string]$Ver, [switch]$Except) {
    # releases\<ver>\runtime\으로 실행 중인 python 프로세스. -Except면 그 버전을 뺀 모든 버전
    # (재시작하지 않고 남아 있던 더 오래된 버전도 잡기 위해). 다른 사용자 프로세스는 경로를 못 읽어 빠진다.
    $base = (Join-Path $Releases '').ToLowerInvariant()
    $rt = (Join-Path $Releases "$Ver\runtime\").ToLowerInvariant()
    return @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $p = "$($_.ExecutablePath)".ToLowerInvariant()
            if ($Except) { $p.StartsWith($base) -and $p.Contains('\runtime\') -and -not $p.StartsWith($rt) } else { $p.StartsWith($rt) }
        })
}

function Get-LaunchArgs([string]$CommandLine) {
    # "...\pythonw.exe" -B "...\app\__baro_main__.py" --인자 → 앱 인자 부분
    if ($CommandLine -match '__baro_main__\.py"?\s*(.*)$') { return $Matches[1].Trim() }
    return ''
}

function Start-AppAsOwner([string]$Ver, $App) {
    # cmd(launch.cmd)를 거치지 않는다: 예전 명령줄의 인자에 & | 같은 문자가 있으면 cmd가 명령으로 해석한다.
    # 예전 프로세스도 '<python(w).exe> <옵션> -B "<app>\__baro_main__.py" <인자>'였으므로 같은 인자 문자열을
    # CreateProcess에 그대로 넘기면 argv가 같다. 실행 파일은 그 프로세스와 같은 것(python.exe/pythonw.exe).
    $rel = Join-Path $Releases $Ver
    $exe = Join-Path $rel ("runtime\" + $(if ($App.exe -ieq 'python.exe') { 'python.exe' } else { 'pythonw.exe' }))
    $argLine = (Get-PyFlags $rel) + "-B `"$(Join-Path $rel 'app\__baro_main__.py')`"" + $(if ($App.args) { ' ' + $App.args } else { '' })
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    if (-not (Test-IsAdmin) -and $App.owner -ieq $me) {
        Start-Process -FilePath $exe -ArgumentList $argLine -WorkingDirectory $Root
        return
    }
    # 관리자 권한으로 실행 중이거나 다른 사용자의 앱: 그 사용자 권한(제한된 토큰)으로 한 번 실행하는 작업을 만들어 띄운다.
    # 실행 시간 제한 없음(기본 72시간이면 앱이 끊긴다), 우선순위 보통(기본 7은 보통보다 낮음). 등록을 지워도 프로세스는 계속 돈다.
    $name = 'restart-' + [guid]::NewGuid().ToString('N').Substring(0, 12)
    $action = New-ScheduledTaskAction -Execute $exe -Argument $argLine -WorkingDirectory $Root
    $principal = New-ScheduledTaskPrincipal -UserId $App.owner -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4
    try {
        $null = Register-ScheduledTask -TaskName $name -TaskPath '\baro\' -Action $action -Principal $principal -Settings $settings -Force
        Start-ScheduledTask -TaskPath '\baro\' -TaskName $name
        $deadline = (Get-Date).AddSeconds(10)
        do { Start-Sleep -Milliseconds 300 } while ((Get-ScheduledTaskInfo -TaskPath '\baro\' -TaskName $name).LastTaskResult -eq 267011 -and (Get-Date) -lt $deadline)   # 267011: 아직 실행 전
    } catch {
        Add-Warning "새 버전을 $($App.owner) 계정으로 띄우지 못했습니다: $($_.Exception.Message). 앱을 직접 실행하세요."
    } finally {
        Unregister-ScheduledTask -TaskPath '\baro\' -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
    }
}

function Restart-App([string]$NewVer) {
    # 새 버전이 아닌 버전으로 실행 중인 GUI 앱에 종료를 요청(WM_CLOSE)하고, 다 끝나면 같은 인자로 새 버전을 띄운다.
    # 강제 종료는 하지 않는다: 창이 없거나, 다른 세션이거나, 시간 안에 안 끝나면 경고만 남긴다.
    $info = [ordered]@{ running = 0; closed = 0; started = @() }
    $Result['restart'] = $info
    $procs = @(Get-AppProcesses $NewVer -Except)   # 하나만 나오면 CIM 객체의 .Count가 $null이라 배열로 고정
    $info.running = $procs.Count
    if ($procs.Count -eq 0) { return '실행 중인 앱이 없어 새로 띄우지 않았습니다.' }
    $ids = @($procs | ForEach-Object ProcessId)
    $mains = @($procs | Where-Object { $ids -notcontains $_.ParentProcessId })
    $mySession = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $other = @($mains | Where-Object { $_.SessionId -ne $mySession })
    if ($other.Count) {
        Add-Warning "다른 Windows 세션에서 실행 중이라 재시작하지 않았습니다(PID $(($other | ForEach-Object ProcessId) -join ', ')). 그 세션에서 앱을 다시 시작해야 새 버전이 됩니다."
        return '재시작하지 않음(다른 세션).'
    }
    $toStart = @()
    foreach ($m in $mains) {
        $p = Get-Process -Id $m.ProcessId -ErrorAction SilentlyContinue
        # 다시 띄울 계정: 그 앱을 실행하던 사용자. 모르면 끄지 않는다(관리자 권한으로 대신 띄우지 않기 위해).
        $owner = $null
        try { $o = Invoke-CimMethod -InputObject $m -MethodName GetOwner -ErrorAction Stop; if ($o.ReturnValue -eq 0 -and $o.User) { $owner = "$($o.Domain)\$($o.User)" } } catch { }
        if (-not $owner) {
            Add-Warning "실행 중인 앱(PID $($m.ProcessId))의 실행 계정을 확인하지 못해 자동으로 끄지 않았습니다. 직접 재시작해야 새 버전이 됩니다."
        } elseif ($p -and $p.MainWindowHandle -ne [IntPtr]::Zero -and $p.CloseMainWindow()) {
            $info.closed++
            $toStart += , @{ exe = [string]$m.Name; args = (Get-LaunchArgs ([string]$m.CommandLine)); owner = $owner }
        } else {
            Add-Warning "창이 없는 프로세스(PID $($m.ProcessId))는 자동으로 끄지 않습니다. 직접 재시작해야 새 버전이 됩니다."
        }
    }
    if ($toStart.Count -eq 0) { return '재시작하지 않음(종료 요청을 받을 창 없음).' }
    $deadline = (Get-Date).AddSeconds($RestartTimeoutSec)
    do {
        $alive = @($ids | Where-Object { Get-Process -Id $_ -ErrorAction SilentlyContinue })
        if ($alive.Count -eq 0) { break }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)
    if ($alive.Count) {
        Add-Warning "종료 요청 후 $RestartTimeoutSec 초 안에 끝나지 않아 새 버전을 띄우지 않았습니다(PID $($alive -join ', ')). 앱을 닫으면 다음 실행부터 새 버전입니다."
        return '재시작하지 않음(종료 대기 시간 초과).'
    }
    foreach ($a in $toStart) { Start-AppAsOwner $NewVer $a }
    $deadline = (Get-Date).AddSeconds(20)
    do {
        $new = @(Get-AppProcesses $NewVer)
        if ($new.Count -ge $toStart.Count) { break }
        Start-Sleep -Milliseconds 300
    } while ((Get-Date) -lt $deadline)
    $info.started = @($new | ForEach-Object ProcessId)
    if ($new.Count -eq 0) { Add-Warning '새 버전을 띄웠지만 20초 안에 프로세스를 확인하지 못했습니다. 앱 로그를 확인하세요.' }
    return "앱 재시작: $($info.closed)개 종료 → 새 버전 $($new.Count)개 실행(PID $($info.started -join ', '))."
}

# ---------------------------------------------------------------- 동작

function Invoke-Install {
    $lock = Open-Lock
    Protect-AppRoot   # 복구·current.txt보다 먼저: 다른 계정이 쓸 수 있던 동안 바뀐 상태를 쓰기 전에 막는다
    if (Read-Current) { Complete-Action 17 "이미 설치돼 있습니다(현재 $(Read-Current)). 업데이트는 apply를 쓰세요." }
    [void](Invoke-Recover)
    $pkg = Open-VerifiedPackage ''
    $Result.to = $pkg.Version
    Test-PathLengths $pkg
    $staging = Expand-Staging $pkg
    $pkg.Zip.Dispose()
    $hc = Invoke-HealthCheck $staging $pkg.Manifest
    if (-not $hc.ok) { Remove-Item -LiteralPath $staging -Recurse -Force; Complete-Action 13 "헬스체크 실패로 설치하지 않았습니다. $($hc.detail)" }
    [void](Install-Staging $staging $pkg.Version)
    Set-FileAtomic $CurrentFile $pkg.Version
    Write-RootLauncher
    if ((Get-Trust).source -eq 'kit') { Save-TrustStore (Get-Trust) }   # 이후로는 <루트>\baro\trust.json이 기준
    # 이 장비가 앞으로 믿을 키의 출발점: 사람이 키트 README(빌드 PC에서 만든 것)의 ID와 맞춰 본다
    $ids = @((Get-Trust).keys | ForEach-Object { $_.id })
    $Result['trust_keys'] = $ids
    $lock.Dispose()
    Complete-Action 0 "설치 완료: $($pkg.AppId) $($pkg.Version) ($($hc.detail)). 실행: $(Join-Path $Root 'launch.cmd'). 신뢰 키 ID: $($ids -join ', ') (빌드 PC에서 만든 키트 README의 ID와 같은지 확인하세요)"
}

function Invoke-Apply {
    $lock = Open-Lock
    Protect-AppRoot
    [void](Invoke-Recover)
    $cur = Read-Current
    if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다. 처음에는 install을 쓰세요.' }
    $Result.from = $cur
    $curM = Read-Manifest (Join-Path $Releases $cur)
    $curApp = [string](Get-Field $curM 'app_id' '')
    $pkg = Open-VerifiedPackage $curApp
    $Result.to = $pkg.Version
    if ($curApp -and $pkg.AppId -ne $curApp) { $pkg.Zip.Dispose(); Complete-Action 15 "다른 앱의 패키지입니다(설치: $curApp, 패키지: $($pkg.AppId))." }
    if ((ConvertTo-VersionKey $pkg.Version) -eq (ConvertTo-VersionKey $cur) -and $pkg.Version -ne $cur) {
        $pkg.Zip.Dispose(); Complete-Action 12 "같은 버전입니다(표기만 다름: 현재 $cur, 패키지 $($pkg.Version)). 버전을 올려 다시 빌드하세요."
    }
    if ((ConvertTo-VersionKey $pkg.Version) -le (ConvertTo-VersionKey $cur)) {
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
    if ((Test-ServiceRoot) -and -not $NoRestart) {
        # 서버 모드: 정지 → pre_start → 전환 → 시작 → health_url (실패하면 Complete-Action 19로 끝남)
        $tail = Invoke-ServiceSwitch $cur $pkg.Version $true ($pkg.Schema -gt $curSchema)
    } else {
        Switch-Current $cur $pkg.Version
        Write-RootLauncher   # 루트의 cmd와 키트 사본을 이번에 실행한 키트로
        $tail = '실행 중인 앱은 재시작해야 새 버전으로 바뀝니다(-Restart로 자동 재시작).'
        if (Test-ServiceRoot) { $tail = '-NoRestart: 서비스는 이전 버전으로 계속 돕니다. service stop/start로 바꾸세요.' }
        elseif ($Restart) { $tail = Restart-App $pkg.Version }   # 이전 버전 폴더 정리 전에(실행 중이면 지워지지 않으므로)
    }
    Remove-OldReleasesSafe @($pkg.Version, $cur)
    $lock.Dispose()
    Complete-Action 0 "적용 완료: $cur → $($pkg.Version) ($($hc.detail)). $tail"
}

function Invoke-Rollback {
    $lock = Open-Lock
    Protect-AppRoot
    [void](Invoke-Recover)
    $cur = Read-Current
    if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다.' }
    $Result.from = $cur
    $all = Get-Releases
    if ($Version) {
        $target = $all | Where-Object { $_.Version -eq $Version } | Select-Object -First 1
        if (-not $target) { Complete-Action 17 "장비에 $Version 버전이 없습니다. 있는 버전: $(($all | ForEach-Object Version) -join ', ')" }
    } else {
        $target = $all | Where-Object { $_.Sort -lt (ConvertTo-VersionKey $cur) } | Select-Object -First 1
        if (-not $target) { Complete-Action 17 "현재 $cur 보다 낮은 버전이 장비에 없습니다." }
    }
    if ($target.Version -eq $cur) { Complete-Action 17 "이미 $cur 입니다." }
    $Result.to = $target.Version
    $curSchema = [int](Get-Field (Read-Manifest (Join-Path $Releases $cur)) 'data_schema' 1)
    $tgtSchema = [int](Get-Field (Read-Manifest $target.Path) 'data_schema' 1)
    if ($tgtSchema -lt $curSchema -and -not $Force) {
        Complete-Action 16 "데이터 스키마가 낮아져 롤백을 막았습니다($curSchema → $tgtSchema). 데이터를 직접 확인한 뒤 -Force로 실행하세요."
    }
    $script:IntegrityNote = ''
    $integrity = Test-ReleaseIntegrity $target.Path
    if ($integrity -eq 11) { Complete-Action 11 "롤백 대상 $($target.Version)의 서명을 받아들일 수 없어 롤백하지 않았습니다. $script:IntegrityNote" }
    if ($integrity -ne 0) { Complete-Action $integrity "롤백 대상 $($target.Version)의 무결성 검사 실패(손상·변조). 롤백하지 않았습니다. $script:IntegrityNote" }
    if ((Test-ServiceRoot) -and -not $NoRestart) {
        $tail = Invoke-ServiceSwitch $cur $target.Version $false $false
    } else {
        Switch-Current $cur $target.Version
        Write-RootLauncher
        $tail = '실행 중인 앱은 재시작해야 바뀝니다(-Restart로 자동 재시작).'
        if (Test-ServiceRoot) { $tail = '-NoRestart: 서비스는 이전 버전으로 계속 돕니다.' }
        elseif ($Restart) { $tail = Restart-App $target.Version }
    }
    # 자동 업데이트가 켜져 있으면, 되돌린 버전을 다음 확인 때 다시 올리지 않게 보류한다
    if (Get-Command Add-UpdateHold -ErrorAction SilentlyContinue) { $tail += (Add-UpdateHold $cur) }
    $lock.Dispose()
    Complete-Action 0 "롤백 완료: $cur → $($target.Version). $tail"
}

function Invoke-TrustAction {
    if (-not $Package) { Complete-Action 2 '-Package(신뢰 키 변경 문서 .trust.json)가 필요합니다.' }
    if (-not (Test-Path -LiteralPath $Package)) { Complete-Action 2 "파일이 없습니다: $Package" }
    $lock = Open-Lock
    $cur = Read-Current
    $app = if ($cur) { [string](Get-Field (Read-Manifest (Join-Path $Releases $cur)) 'app_id' '') } else { '' }
    $msg = Invoke-TrustStatement ([IO.File]::ReadAllBytes([IO.Path]::GetFullPath($Package))) $app $true
    if ((Get-Trust).source -eq 'kit') { Save-TrustStore (Get-Trust) }
    $lock.Dispose()
    $Result['trusted_keys'] = @((Get-Trust).keys | ForEach-Object id)
    Complete-Action 0 $msg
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
    $Result['pubkey'] = (Test-Path -LiteralPath $PubKeyFile) -or (Test-Path -LiteralPath $TrustFile)
    $Result['script_version'] = $ScriptVersion
    if ($Result['pubkey']) {
        $T = Get-Trust
        $Result['trust'] = [ordered]@{ source = $T.source; seq = $T.seq
            keys = @($T.keys | ForEach-Object id); revoked = @($T.revoked | ForEach-Object id) }
    }
    if (-not $Json) {
        Write-Host "앱 루트: $Root"
        Write-Host "현재 버전: $(if ($cur) { $cur } else { '(설치 안 됨)' })$(if ($Result['pending']) { '  (미완료 전환 있음: recover 필요)' })"
        foreach ($r in $rels) { Write-Host ("  {0} {1,-10} app={2} schema={3}" -f $(if ($r.current) { '*' } else { ' ' }), $r.version, $r.app_id, $r.data_schema) }
        if ($Result['trust']) {
            Write-Host "신뢰 키($($Result.trust.source), seq $($Result.trust.seq)): $($Result.trust.keys -join ', ')$(if ($Result.trust.revoked.Count) { "  / 폐기: $($Result.trust.revoked -join ', ')" })"
        }
        Write-Host "PowerShell $($Result['powershell']) / $($Result['language_mode']) / 공개키 $(if ($Result['pubkey']) { '있음' } else { '없음' }) / 스크립트 $ScriptVersion"
        exit 0
    }
    Complete-Action 0 'status'
}

function Invoke-Verify {
    $cur = Read-Current
    if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다.' }
    $Result.to = $cur
    $script:IntegrityNote = ''
    $code = Test-ReleaseIntegrity (Join-Path $Releases $cur)
    switch ($code) {
        0 { Complete-Action 0 "verify OK: $cur (서명·파일 해시 일치, 추가 파일 없음)" }
        10 { Complete-Action 10 "verify 실패: $cur 의 파일이 매니페스트와 다릅니다(손상·변조·자기 쓰기). $script:IntegrityNote" }
        default { Complete-Action 11 "verify 실패: $cur 의 매니페스트 서명을 받아들일 수 없습니다. $script:IntegrityNote" }
    }
}

$ServiceScript = Join-Path $PSScriptRoot 'baro-service.ps1'
if (Test-Path -LiteralPath $ServiceScript) { . $ServiceScript }
elseif ($Action -in 'service', 'schedule', 'update') { Complete-Action 2 "baro-service.ps1이 키트에 없습니다: $ServiceScript (baro apply-kit으로 키트를 다시 만드세요)" }
$UpdateScript = Join-Path $PSScriptRoot 'baro-update.ps1'
if (Test-Path -LiteralPath $UpdateScript) { . $UpdateScript }
elseif ($Action -eq 'update') { Complete-Action 2 "baro-update.ps1이 키트에 없습니다: $UpdateScript (baro apply-kit으로 키트를 다시 만드세요)" }

try {
    if ($Action -in 'install', 'apply', 'rollback', 'trust', 'service', 'schedule') { Test-KitWritable }
    if ($Action -eq 'update' -and $Op -eq 'install') { Test-KitWritable }
    switch ($Action) {
        'install' { Invoke-Install }
        'apply' { Invoke-Apply }
        'rollback' { Invoke-Rollback }
        'recover' { Invoke-RecoverAction }
        'status' { Invoke-Status }
        'verify' { Invoke-Verify }
        'trust' { Invoke-TrustAction }
        'service' { Invoke-ServiceAction }
        'schedule' { Invoke-ScheduleAction }
        'update' { Invoke-UpdateAction }
    }
} catch {
    Complete-Action 20 "입출력 오류: $($_.Exception.GetType().Name): $($_.Exception.Message)"
}
