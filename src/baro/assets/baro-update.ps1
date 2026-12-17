# baro 자동 업데이트(baro-apply.ps1이 dot-source한다. 단독 실행하지 않는다).
#
#   update install -Root <루트> -Channel <폴더> (-Daily HH:mm | -EveryMinutes N) [-Window HH:mm-HH:mm]
#                  [-ReportTo <폴더>] [-SourceCredential] [-AllowTrustChange] [-AllowSchemaUp]   (관리자)
#   update run     [-Channel <폴더>]   작업이 부른다. 사람이 "지금 확인"으로 실행해도 된다
#   update status | pause | resume | uninstall
#
# 장비는 채널 폴더의 zip을 직접 고르지 않는다. `baro publish`가 쓴 서명된 인덱스(<app_id>.channel.json)에
# 이름이 오른 버전만 받는다. 인덱스 seq는 본 적 있는 값보다 낮으면 무시한다(철회한 옛 버전의 재전송 방지).
# 적용은 자식 프로세스의 apply가 한다(서명·해시·버전·스키마·헬스체크·서비스 재시작과 되돌림 그대로).
# 키트(이 스크립트)는 자동으로 바꾸지 않는다. 작업은 강화된 루트 안의 키트 사본을 SYSTEM으로 실행한다.

$UpdateConfigFile = Join-Path $Root 'baro\update.json'
$UpdateStateFile = Join-Path $Root 'baro\update-state.json'
$UpdateCredFile = Join-Path $Root 'baro\update-cred.bin'
$UpdateLockFile = Join-Path $Root 'baro\update.lock'
$UpdateStateLock = Join-Path $Root 'baro\update-state.lock'
$IncomingDir = Join-Path $Root 'baro\incoming'
$PermanentCodes = @(11, 12, 14, 15, 16, 18)   # 같은 인덱스(seq)로는 다시 시도하지 않음
$EnvironmentCodes = @(10, 20)                  # 받기 실패·공간 부족 등: 횟수 제한 없이(간격은 최대 24시간) 계속 재시도
$MaxTries = 3                                  # 그 밖(13 헬스체크·19 서비스 상태 등)은 이 횟수까지 간격을 늘려 재시도
$MaxRetryMinutes = 1440
$ChannelFilePattern = '^[A-Za-z0-9][A-Za-z0-9._-]*\.zip$'
# update run이 쓰는 상태 항목. paused·holds는 사람(pause·resume·rollback)이 쓰므로 run은 덮어쓰지 않는다.
$RunOwnedKeys = @('last_seq', 'last_sha256', 'channel_version', 'attempts', 'manual', 'manual_key', 'last_source_ok', 'last_check', 'last_result', 'last_error')

function Read-JsonHashtable([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    $m = ConvertFrom-JsonBytes ([IO.File]::ReadAllBytes($Path))
    $o = @{}; foreach ($k in $m.Keys) { $o[$k] = $m[$k] }
    return $o
}

function Save-JsonHashtable([string]$Path, $Obj) {
    Set-FileAtomic $Path (ConvertTo-Json -InputObject $Obj -Depth 6)
}

function Read-UpdateState {
    $s = Read-JsonHashtable $UpdateStateFile
    if (-not $s) { $s = @{} }
    foreach ($k in 'last_seq', 'paused', 'holds', 'attempts') { if (-not $s.ContainsKey($k)) { $s[$k] = $null } }
    if ($null -eq $s['last_seq']) { $s['last_seq'] = 0 }
    if ($null -eq $s['paused']) { $s['paused'] = $false }
    $s['holds'] = @($s['holds'] | Where-Object { $_ })
    $att = @{}
    if ($s['attempts']) { foreach ($k in $s['attempts'].Keys) { $v = @{}; foreach ($kk in $s['attempts'][$k].Keys) { $v[$kk] = $s['attempts'][$k][$kk] }; $att[$k] = $v } }
    $s['attempts'] = $att
    return $s
}

function Edit-UpdateState([scriptblock]$Change) {
    # update-state.json의 읽기-수정-쓰기는 이 짧은 잠금 안에서 한다. 작업의 update run(수 분 걸림)과
    # 사람의 rollback·pause·resume이 겹쳐도 서로의 변경을 덮어쓰지 않게.
    [void][IO.Directory]::CreateDirectory((Join-Path $Root 'baro'))
    $deadline = (Get-Date).AddSeconds(15); $h = $null
    while (-not $h) {
        try { $h = [IO.File]::Open($UpdateStateLock, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch {
            if ((Get-Date) -gt $deadline) { Complete-Action 30 '자동 업데이트 상태 파일을 다른 작업이 쓰는 중입니다. 잠시 뒤 다시 실행하세요.' }
            Start-Sleep -Milliseconds 200
        }
    }
    try {
        $s = Read-UpdateState
        $null = & $Change $s
        Save-JsonHashtable $UpdateStateFile $s
        return $s
    } finally { $h.Dispose() }
}

function Test-SameVersion([string]$A, [string]$B) {
    try { return ((ConvertTo-VersionKey $A) -eq (ConvertTo-VersionKey $B)) } catch { return ($A -eq $B) }
}

function Add-UpdateHold([string]$Ver) {
    # rollback이 부른다. 자동 업데이트를 쓰지 않는 루트면 아무것도 하지 않는다.
    # (update install 없이 update run -Channel로만 쓰는 루트도 상태 파일이 있으면 보류한다)
    if (-not (Test-Path -LiteralPath $UpdateConfigFile) -and -not (Test-Path -LiteralPath $UpdateStateFile)) { return '' }
    $null = Edit-UpdateState { param($s) if (-not @($s['holds'] | Where-Object { Test-SameVersion $_ $Ver }).Count) { $s['holds'] = @($s['holds']) + $Ver } }
    return " 자동 업데이트가 $Ver 을(를) 다시 올리지 않게 보류했습니다(더 높은 버전이 게시되면 그것을 받습니다. 해제: update resume -Version $Ver)."
}

function Test-InWindow([string]$Spec) {
    if (-not $Spec) { return $true }
    if ($Spec -notmatch '^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$') { Complete-Action 2 "-Window 형식은 HH:mm-HH:mm(00:00~23:59)입니다: $Spec" }
    if ("$($Matches[1]):$($Matches[2])" -eq "$($Matches[3]):$($Matches[4])") { Complete-Action 2 "-Window의 시작과 끝이 같습니다: $Spec (하루 종일이면 -Window를 빼세요)" }
    $now = (Get-Date).TimeOfDay
    $a = New-TimeSpan -Hours $Matches[1] -Minutes $Matches[2]
    $b = New-TimeSpan -Hours $Matches[3] -Minutes $Matches[4]
    if ($a -le $b) { return ($now -ge $a -and $now -lt $b) }
    return ($now -ge $a -or $now -lt $b)   # 22:00-04:00처럼 자정을 넘는 창
}

function Get-ShareRoot([string]$Path) {
    if ($Path -match '^(\\\\[^\\]+\\[^\\]+)') { return $Matches[1] }
    return $null
}

$script:MappedShares = @()

function Connect-UpdateSource([string[]]$Paths) {
    # 워크그룹 NAS: 저장한 계정으로 이번 실행 동안만 연결(게스트·익명 접근에 기대지 않는다).
    # 채널과 상태 보고(-ReportTo) 공유 모두. 연결은 끝날 때 끊는데, 이 실행이 만든 연결만 끊는다
    # (SYSTEM의 다른 작업이 이미 쓰고 있던 같은 공유 연결은 건드리지 않음).
    if (-not (Test-Path -LiteralPath $UpdateCredFile)) { return }
    $shares = @($Paths | Where-Object { $_ } | ForEach-Object { Get-ShareRoot $_ } | Where-Object { $_ } | Sort-Object -Unique)
    if (-not $shares.Count) { return }
    Add-Type -AssemblyName System.Security
    $plain = [Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes($UpdateCredFile), $null, 'LocalMachine')
    $c = ConvertFrom-JsonBytes $plain
    foreach ($share in $shares) {
        if (Get-SmbMapping -RemotePath $share -ErrorAction SilentlyContinue) { continue }
        try {
            $null = New-SmbMapping -RemotePath $share -UserName ([string]$c['user']) -Password ([string]$c['password']) -Persistent $false -ErrorAction Stop
            $script:MappedShares += $share
        } catch { if ($_.Exception.Message -notmatch 'already|이미|1219') { throw } }
    }
}

function Disconnect-UpdateSource {
    foreach ($share in $script:MappedShares) { try { Remove-SmbMapping -RemotePath $share -Force -ErrorAction Stop } catch { } }
    $script:MappedShares = @()
}

function Get-RunningVersions {
    $vers = @()
    foreach ($r in (Get-Releases)) { if (@(Get-AppProcesses $r.Version).Count) { $vers += $r.Version } }
    return , $vers
}

function Read-ChannelIndex([string]$ChannelDir, [string]$AppId) {
    # 반환: @{ ok; code; message; idx }. 서명은 이 장비의 신뢰 키로 확인한다(signer_key 필드는 믿지 않음).
    $p = Join-Path $ChannelDir "$AppId.channel.json"
    if (-not (Test-Path -LiteralPath $ChannelDir)) { return @{ ok = $false; code = 20; message = "채널 폴더에 접근할 수 없습니다: $ChannelDir" } }
    if (-not (Test-Path -LiteralPath $p)) { return @{ ok = $false; code = 0; message = "채널에 $AppId 인덱스가 없습니다(baro publish 전)." } }
    if ((Get-Item -LiteralPath $p).Length -gt 64KB) { return @{ ok = $false; code = 14; message = '채널 인덱스가 너무 큽니다.' } }
    try {
        $envl = ConvertFrom-JsonBytes ([IO.File]::ReadAllBytes($p))
        $payload = [Convert]::FromBase64String([string](Get-Field $envl 'payload' ''))
        $sig = [string](Get-Field $envl 'signature' '')
        $idx = ConvertFrom-JsonBytes $payload
    } catch { return @{ ok = $false; code = 14; message = "채널 인덱스 형식이 잘못됐습니다: $($_.Exception.Message)" } }
    if ([string](Get-Field $envl 'type' '') -ne 'baro-channel') { return @{ ok = $false; code = 14; message = '채널 인덱스가 아닙니다(type).' } }
    if (-not (Find-Signer $payload $sig)) { return @{ ok = $false; code = 11; message = (Get-SignatureFailure $payload $sig '채널 인덱스가') } }
    if ([string](Get-Field $idx 'type' '') -ne 'baro-channel' -or [int](Get-Field $idx 'schema_version' 0) -ne 1) {
        return @{ ok = $false; code = 14; message = '채널 인덱스 형식 버전을 지원하지 않습니다.' }
    }
    $i = @{ app_id = [string](Get-Field $idx 'app_id' ''); version = [string](Get-Field $idx 'version' '')
        channel = [string](Get-Field $idx 'channel' '')
        file = [string](Get-Field $idx 'file' ''); sha256 = ([string](Get-Field $idx 'sha256' '')).ToLowerInvariant()
        size = [long](Get-Field $idx 'size' 0); seq = [long](Get-Field $idx 'seq' 0) }
    if ($i.app_id -ne $AppId) { return @{ ok = $false; code = 15; message = "다른 앱의 채널 인덱스입니다($($i.app_id))." } }
    # 같은 키로 서명한 다른 채널(예: pilot)의 인덱스를 이 채널 폴더(예: all)로 복사해 온 것은 받지 않는다
    $myChannel = Split-Path -Leaf ($ChannelDir.TrimEnd('\', '/'))
    if ($i.channel -ne $myChannel) { return @{ ok = $false; code = 15; message = "다른 채널의 인덱스입니다(인덱스: '$($i.channel)', 이 장비: '$myChannel'). 공유에서 인덱스가 복사됐는지 확인하세요." } }
    if ($i.version -notmatch $VersionPattern -or $i.file -notmatch $ChannelFilePattern -or $i.sha256 -notmatch '^[0-9a-f]{64}$' -or $i.size -le 0 -or $i.seq -le 0) {
        return @{ ok = $false; code = 14; message = '채널 인덱스 값이 잘못됐습니다(버전·파일 이름·해시·크기·seq).' }
    }
    return @{ ok = $true; code = 0; idx = $i }
}

function Test-ZipForManualAction([string]$ZipPath, [int]$CurSchema) {
    # 무인 적용하지 않는 것: 패키지 속 신뢰 키 변경(-AllowTrustChange 없을 때), 데이터 스키마 상향(-AllowSchemaUp 없을 때)
    $zip = [IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        $cfg = $script:UpdCfg
        if ($zip.GetEntry($TrustEntry) -and -not $cfg['allow_trust_change']) {
            return @{ code = 18; message = '패키지에 신뢰 키 변경 문서가 들어 있어 무인 적용하지 않았습니다. 관리자가 직접 apply하세요(또는 update install -AllowTrustChange).' }
        }
        $e = $zip.GetEntry('manifest.json')
        $mb = if ($e) { Read-EntryBounded $e 64MB } else { $null }
        if ($null -eq $mb) { return @{ code = 14; message = '패키지 매니페스트를 읽을 수 없습니다.' } }
        $schema = [int](Get-Field (ConvertFrom-JsonBytes $mb) 'data_schema' 1)
        if ($schema -gt $CurSchema -and -not $cfg['allow_schema_up']) {
            return @{ code = 16; message = "데이터 스키마가 올라가는 업데이트($CurSchema → $schema)라 무인 적용하지 않았습니다. 관리자가 직접 apply하세요(또는 update install -AllowSchemaUp)." }
        }
    } finally { $zip.Dispose() }
    return $null
}

function Invoke-UpdateRun {
    # 반환: @{ code; message } — 상태 기록은 호출한 쪽이 한다(여기서 Complete-Action으로 끝내지 않는다)
    $cfg = $script:UpdCfg
    $st = $script:UpdState
    if ($st['paused']) { return @{ code = 0; message = '자동 업데이트가 일시 정지돼 있습니다(update resume).' } }
    foreach ($p in @($Root, $Releases, (Join-Path $Root 'baro'))) {
        $w = @(Get-OtherWriters $p)
        if ($w.Count) { return @{ code = 17; message = "앱 루트를 다른 계정이 수정할 수 있어 자동 업데이트를 하지 않았습니다(${p}: $($w -join ', ')). 관리자 PowerShell에서 apply나 update install을 다시 실행해 권한을 강화하세요." } }
    }
    $cur = Read-Current
    if (-not $cur) { return @{ code = 17; message = '설치되지 않은 앱 루트입니다.' } }
    $curM = Read-Manifest (Join-Path $Releases $cur)
    $app = [string](Get-Field $curM 'app_id' '')
    $r = Read-ChannelIndex $cfg['channel'] $app
    $st['last_source_ok'] = ($r.code -ne 20)
    if (-not $r.ok) { return @{ code = $r.code; message = $r.message } }
    $i = $r.idx
    if ($i.seq -lt [long]$st['last_seq']) {
        return @{ code = 0; message = "채널 인덱스 seq $($i.seq) 이(가) 이미 본 값($($st['last_seq']))보다 낮아 무시했습니다(재전송·되돌린 공유)." }
    }
    if ($i.seq -eq [long]$st['last_seq'] -and $st['last_sha256'] -and $i.sha256 -ne [string]$st['last_sha256']) {
        # 같은 seq인데 다른 패키지: 같은 키로 두 번 publish(수동 --seq)했거나 다른 채널의 인덱스가 섞임. 앞서 본 것을 유지한다.
        return @{ code = 15; message = "채널 인덱스 seq $($i.seq) 이(가) 앞서 본 인덱스와 같은데 패키지가 다릅니다. publish 기록을 확인하고 더 큰 seq로 다시 publish하세요." }
    }
    $st['last_seq'] = $i.seq
    $st['last_sha256'] = $i.sha256
    $st['channel_version'] = $i.version
    $key = "$($i.seq)|$($i.sha256)"
    if ($st['manual'] -and [string]$st['manual_key'] -ne $key) { $st['manual'] = $null; $st['manual_key'] = $null }   # 다른 인덱스가 오면 이전 '수동 조치'는 지난 일
    if ((ConvertTo-VersionKey $i.version) -le (ConvertTo-VersionKey $cur)) { $st['manual'] = $null; return @{ code = 0; message = "최신입니다(현재 $cur, 채널 $($i.version))." } }
    if (@($st['holds'] | Where-Object { Test-SameVersion $_ $i.version }).Count) { return @{ code = 0; message = "$($i.version) 은(는) rollback으로 되돌린 버전이라 보류 중입니다." } }

    # 영구 거부(서명·다운그레이드·스키마 등)는 그 조건(현재 버전·신뢰 키)이 바뀌면 다시 평가한다.
    # 헬스체크 실패 같은 재시도 대상은 조건이 바뀌어도 대기 간격·횟수를 지킨다(롤백 직후 같은 실패를 되풀이하지 않게).
    $ctx = "$cur|$((Get-Trust).seq)"
    $a = $st['attempts'][$key]
    if ($a -and $PermanentCodes -contains [int]$a['code'] -and [string]$a['ctx'] -ne $ctx) { $a = $null }
    if ($a) {
        if ($PermanentCodes -contains [int]$a['code']) { return @{ code = 0; message = "$($i.version) 은(는) 이전 시도에서 거부됐습니다($($a['code'])): $($a['message'])" } }
        if ([int]$a['count'] -ge $MaxTries -and $EnvironmentCodes -notcontains [int]$a['code']) { return @{ code = 0; message = "$($i.version) 재시도 한계($MaxTries회)에 도달했습니다. 새로 publish하거나 관리자가 직접 apply하세요. 마지막 오류: $($a['message'])" } }
        if ($a['next']) {
            # 다음 시도 시각은 UTC로 저장한다(서머타임·로컬 시각 반복에 흔들리지 않게). 옛 기록(오프셋 없음)은 로컬로 읽힌다.
            $next = [DateTimeOffset]::Parse([string]$a['next'], [Globalization.CultureInfo]::InvariantCulture)
            if ([DateTimeOffset]::UtcNow -lt $next) { return @{ code = 0; message = "$($i.version) 재시도 대기 중(다음: $($next.LocalDateTime.ToString('yyyy-MM-dd HH:mm'))). 마지막 오류($($a['code'])): $($a['message'])" } }
        }
    }

    # 받기: 강화된 baro\incoming으로. 공간 확인, 해시·크기 대조
    $free = (New-Object IO.DriveInfo([IO.Path]::GetPathRoot($Root))).AvailableFreeSpace
    if ($free -lt ($i.size * 3 + 1GB)) { return (Register-UpdateAttempt $key $ctx $a 20 "디스크 여유 공간이 부족합니다(필요 $([math]::Round(($i.size * 3 + 1GB) / 1GB, 1))GB, 남음 $([math]::Round($free / 1GB, 1))GB).") }
    [void][IO.Directory]::CreateDirectory($IncomingDir)
    $inc = Join-Path $IncomingDir $i.file
    $have = (Test-Path -LiteralPath $inc) -and ((Get-Item -LiteralPath $inc).Length -eq $i.size) -and ((Get-FileSha256 $inc) -eq $i.sha256)
    if (-not $have) {
        Get-ChildItem -LiteralPath $IncomingDir -File | Remove-Item -Force -ErrorAction SilentlyContinue   # 이전 회차의 다른 파일
        $src = Join-Path $cfg['channel'] $i.file
        if (-not (Test-Path -LiteralPath $src)) { return (Register-UpdateAttempt $key $ctx $a 20 "인덱스가 가리키는 패키지가 채널에 없습니다: $($i.file)") }
        try { Copy-Item -LiteralPath $src -Destination "$inc.part" -Force -ErrorAction Stop }
        catch {
            Remove-Item -LiteralPath "$inc.part" -Force -ErrorAction SilentlyContinue
            return (Register-UpdateAttempt $key $ctx $a 20 "패키지를 받는 중 오류: $($_.Exception.Message)")
        }
        if ((Get-Item -LiteralPath "$inc.part").Length -ne $i.size -or (Get-FileSha256 "$inc.part") -ne $i.sha256) {
            Remove-Item -LiteralPath "$inc.part" -Force
            return (Register-UpdateAttempt $key $ctx $a 10 "받은 패키지의 크기·해시가 채널 인덱스와 다릅니다: $($i.file)")
        }
        Move-Item -LiteralPath "$inc.part" -Destination $inc -Force
    }
    $manual = Test-ZipForManualAction $inc ([int](Get-Field $curM 'data_schema' 1))
    if ($manual) {
        Remove-Item -LiteralPath $inc -Force -ErrorAction SilentlyContinue
        $st['manual'] = $manual.message; $st['manual_key'] = $key
        return (Register-UpdateAttempt $key $ctx $a $manual.code $manual.message)
    }
    if (-not (Test-InWindow ([string]$cfg['window']))) {
        return @{ code = 0; message = "$($i.version) 을(를) 받아 두었습니다. 적용은 시간대 $($cfg['window']) 안에서 합니다." }
    }

    # 적용: 자식 프로세스의 apply(잠금·검증·헬스체크·서비스 재시작과 되돌림을 그대로 쓴다)
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    # 자식은 -Json이라 UTF-8로 쓴다. PS 5.1은 네이티브 출력을 [Console]::OutputEncoding으로 읽으므로,
    # -Json 없이 도는 SYSTEM 작업(콘솔 코드 페이지, 예: CP949)에서도 UTF-8로 읽게 잠시 바꾼다.
    $prevEnc = $null
    try { $prevEnc = [Console]::OutputEncoding; [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false } catch { }
    try {
        $out = & $ps -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $ApplyScriptPath apply -Root $Root -Package $inc -Json -UpdateMode 2>&1 | Out-String
        $code = $LASTEXITCODE
    } finally {
        if ($prevEnc) { try { [Console]::OutputEncoding = $prevEnc } catch { } }
    }
    $msg = "apply 종료 코드 $code"
    $at = $out.IndexOf('{')
    if ($at -ge 0) { try { $j = ConvertFrom-JsonBytes ([Text.Encoding]::UTF8.GetBytes($out.Substring($at))); $msg = [string](Get-Field $j 'message' $msg) } catch { } }
    if ($code -eq 30) { return @{ code = 30; message = "다른 baro 작업이 실행 중이라 다음 회차에 적용합니다." } }   # 시도로 세지 않음
    Remove-Item -LiteralPath $inc -Force -ErrorAction SilentlyContinue
    if ($code -eq 0) {
        $st['attempts'].Remove($key); $st['manual'] = $null
        return @{ code = 0; message = "자동 업데이트: $msg" }
    }
    return (Register-UpdateAttempt $key $ctx $a $code $msg)
}

function Register-UpdateAttempt([string]$Key, [string]$Ctx, $Prev, [int]$Code, [string]$Message) {
    $n = 1; if ($Prev) { $n = [int]$Prev['count'] + 1 }
    $mins = [math]::Min(30 * [math]::Pow(2, [math]::Min($n - 1, 20)), $MaxRetryMinutes)   # 30분, 1시간, 2시간 ... 최대 24시간
    $next = [DateTimeOffset]::UtcNow.AddMinutes($mins).ToString('o')
    $script:UpdState['attempts'][$Key] = @{ code = $Code; message = $Message; count = $n; next = $next; ctx = $Ctx; time = (Get-Date).ToString('s') }
    return @{ code = $Code; message = $Message }
}

function Write-UpdateReport([int]$Code, [string]$Message) {
    # 로컬(baro\update-state.json, 관리자 전용 폴더)에는 항상, -ReportTo가 있으면 공유에도.
    $mem = $script:UpdState
    $mem['last_check'] = (Get-Date).ToString('s')
    $mem['last_result'] = @{ code = $Code; message = $Message; time = (Get-Date).ToString('s') }
    if ($Code -ne 0 -and $Code -ne 30) { $mem['last_error'] = $mem['last_result'] }
    # run이 시작할 때 읽은 사본을 통째로 쓰지 않는다: 그동안 사람이 바꾼 paused·holds는 파일 쪽을 살린다
    $st = Edit-UpdateState { param($s) foreach ($k in $RunOwnedKeys) { $s[$k] = $mem[$k] } }
    $script:UpdState = $st
    $to = [string]$script:UpdCfg['report_to']
    if (-not $to) { return }
    try {
        $cur = $null; try { $cur = Read-Current } catch { }
        if (-not $cur) { return }   # 설치되지 않은 루트: 이름 없는 보고(<PC>--.json)를 쓰지 않는다
        $app = [string](Get-Field (Read-Manifest (Join-Path $Releases $cur)) 'app_id' '')
        # 지금 채널 인덱스(seq)에 대해 남아 있는 실패: "재시도 대기"인 확인 결과(0) 뒤에 실패가 가려지지 않게
        $failing = $null
        foreach ($k in @($st['attempts'].Keys)) {
            if ($k -like "$($st['last_seq'])|*") { $f = $st['attempts'][$k]; $failing = @{ code = $f['code']; count = $f['count']; message = $f['message']; next = $f['next'] } }
        }
        $rep = [ordered]@{ schema_version = 1; type = 'baro-status'; computer = $env:COMPUTERNAME; app_id = $app; root = $Root
            current = $cur; running = (Get-RunningVersions); last_check = $st['last_check']; last_result = $st['last_result']; failing = $failing
            channel = $script:UpdCfg['channel']; channel_version = $st['channel_version']; channel_seq = $st['last_seq']
            paused = [bool]$st['paused']; holds = $st['holds']; manual = $st['manual']
            service = [bool](Test-ServiceInstalled); script_version = $ScriptVersion; trust_keys = @((Get-Trust).keys | ForEach-Object id) }
        # 같은 PC에 같은 앱을 루트 두 곳(예: 라인1·라인2)에 설치해도 보고가 서로 덮어쓰지 않게 루트 해시(작업 이름과 같은 규칙)
        $rh = (Get-BytesSha256Hex ([Text.Encoding]::UTF8.GetBytes($Root.ToLowerInvariant()))).Substring(0, 8)
        $name = (($env:COMPUTERNAME + '--' + $app + '--' + $rh) -replace '[^A-Za-z0-9._-]', '_') + '.json'
        $tmp = Join-Path $to "$name.$PID.tmp"
        [IO.File]::WriteAllText($tmp, (ConvertTo-Json -InputObject $rep -Depth 5), (New-Object Text.UTF8Encoding $false))
        Move-Item -LiteralPath $tmp -Destination (Join-Path $to $name) -Force
    } catch { Add-Warning "상태 보고를 공유에 쓰지 못했습니다($to): $($_.Exception.Message)" }
}

function Save-UpdateCredential {
    # 대화형이면 입력 창, 무인 배포(SCCM 등)면 환경변수 BARO_SOURCE_USER·BARO_SOURCE_PASSWORD
    if ($env:BARO_SOURCE_USER -and $env:BARO_SOURCE_PASSWORD) {
        $user = $env:BARO_SOURCE_USER; $pass = $env:BARO_SOURCE_PASSWORD
    } else {
        $c = Get-Credential -Message '채널 공유 폴더를 읽을 계정(읽기 전용 권장). SYSTEM 작업이 실행할 때마다 이 계정으로 연결합니다.'
        if (-not $c) { Complete-Action 2 '계정 입력이 취소됐습니다.' }
        $user = $c.UserName; $pass = $c.GetNetworkCredential().Password
    }
    Add-Type -AssemblyName System.Security
    $json = ConvertTo-Json -InputObject @{ user = $user; password = $pass } -Compress
    $enc = [Security.Cryptography.ProtectedData]::Protect([Text.Encoding]::UTF8.GetBytes($json), $null, 'LocalMachine')
    # LocalMachine DPAPI는 이 PC의 어느 프로세스든 풀 수 있다 → 파일을 관리자·SYSTEM만 읽게.
    # 쓴 뒤에 권한을 좁히면 그 사이(상속된 Users 읽기)에 열어 둔 핸들로 읽을 수 있으므로, 만들 때부터 그 권한으로 만든다.
    $sec = New-Object Security.AccessControl.FileSecurity
    $sec.SetAccessRuleProtection($true, $false)
    foreach ($sid in 'S-1-5-32-544', 'S-1-5-18') {
        $sec.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule((New-Object Security.Principal.SecurityIdentifier $sid), 'FullControl', 'Allow')))
    }
    if (Test-Path -LiteralPath $UpdateCredFile) { Remove-Item -LiteralPath $UpdateCredFile -Force }
    $fs = New-Object IO.FileStream($UpdateCredFile, [IO.FileMode]::CreateNew, [Security.AccessControl.FileSystemRights]::Write, [IO.FileShare]::None, 4096, [IO.FileOptions]::None, $sec)
    try { $fs.Write($enc, 0, $enc.Length); $fs.Flush($true) } finally { $fs.Dispose() }
    return $user
}

function Invoke-UpdateAction {
    $script:UpdCfg = Read-JsonHashtable $UpdateConfigFile
    if (-not $script:UpdCfg) { $script:UpdCfg = @{} }
    switch ($Op) {
        'install' {
            if (-not (Test-IsAdmin)) { Complete-Action 2 '자동 업데이트 등록은 관리자 PowerShell에서 하세요(SYSTEM 작업을 만듭니다).' }
            if (-not (Read-Current)) { Complete-Action 17 '먼저 install로 앱을 설치하세요.' }
            if (-not $Channel) { Complete-Action 2 '-Channel <채널 폴더>가 필요합니다(baro publish 대상).' }
            if ($Window) { [void](Test-InWindow $Window) }
            if (Test-UnderUserProfile $Root) { Complete-Action 2 "사용자 프로필 아래 루트($Root)는 자동 업데이트를 쓰지 않습니다(SYSTEM이 그 사용자가 바꿀 수 있는 파일을 실행하게 됨)." }
            try { $fmt = (New-Object IO.DriveInfo([IO.Path]::GetPathRoot($Root))).DriveFormat } catch { $fmt = '' }
            if ($fmt -and $fmt -notmatch '^(NTFS|ReFS)$') { Complete-Action 2 "권한을 지원하지 않는 파일 시스템($fmt)의 루트는 자동 업데이트를 쓰지 않습니다." }
            $lock = Open-Lock   # apply·rollback과 같은 순서: 잠금 → 권한 강화
            Protect-AppRoot
            foreach ($p in @($Root, $Releases, (Join-Path $Root 'baro'))) {
                if (Test-WritableByOthers $p) { Complete-Action 20 "앱 루트를 다른 계정이 수정할 수 있습니다($p). 권한 강화에 실패했습니다." }
            }
            $anc = Find-RenamableAncestor $Root
            if ($anc) {
                Complete-Action 20 ("다른 계정이 '$anc' 폴더의 이름을 바꾸거나 지울 수 있어, 같은 경로에 가짜 앱 폴더를 만들면 SYSTEM이 그 파일을 실행합니다. " +
                    "앱 루트를 C:\Program Files\<앱>이나 C:\ProgramData\<앱>으로 옮기거나 그 폴더의 권한을 강화하세요.")
            }
            if ($Daily) {
                $trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::ParseExact($Daily, 'HH:mm', $null)) -RandomDelay (New-TimeSpan -Minutes 10); $desc = "매일 $Daily(+최대 10분)"
            } elseif ($EveryMinutes -gt 0) {
                $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes) -RandomDelay (New-TimeSpan -Minutes ([math]::Min(10, [math]::Max(1, [int]($EveryMinutes / 2)))))
                $desc = "$EveryMinutes 분마다"
            } else { Complete-Action 2 '-Daily HH:mm 또는 -EveryMinutes N이 필요합니다(-Window로 적용 시간대를 따로 제한할 수 있음).' }
            $user = $null
            if ($SourceCredential) { $user = Save-UpdateCredential }
            elseif (Test-Path -LiteralPath $UpdateCredFile) { Remove-Item -LiteralPath $UpdateCredFile -Force }
            Write-RootLauncher   # 작업이 실행할 루트 안 키트 사본을 지금 키트로
            $script = Join-Path $Root 'baro\baro-apply.ps1'
            $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
            $action = New-ScheduledTaskAction -Execute $ps -WorkingDirectory (Join-Path $Root 'baro') `
                -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$script`" update run -Root `"$Root`""
            $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 2) -AllowStartIfOnBatteries `
                -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
            $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
            $name = Get-TaskName 'update'
            $null = Register-ScheduledTask -TaskName $name -TaskPath '\baro\' -Action $action -Trigger $trigger -Settings $settings `
                -Principal $principal -Description "baro update : $Root" -Force
            $cfg = [ordered]@{ channel = $Channel; window = $Window; report_to = $ReportTo; allow_trust_change = [bool]$AllowTrustChange
                allow_schema_up = [bool]$AllowSchemaUp; credential_user = $user; task = "\baro\$name"; trigger = $desc
                installed = (Get-Date).ToString('s') }
            Save-JsonHashtable $UpdateConfigFile $cfg
            $lock.Dispose()
            if (-not $user -and -not (Test-Path -LiteralPath $Channel)) {
                Add-Warning "지금 계정으로 채널 폴더에 접근할 수 없습니다: $Channel. SYSTEM은 도메인에서는 이 PC의 컴퓨터 계정으로, 워크그룹에서는 익명으로 접근합니다. 워크그룹 NAS면 -SourceCredential을 쓰세요."
            }
            if ((Test-ServiceRoot) -and -not $Window) { Add-Warning '서비스 루트인데 -Window가 없어, 업데이트가 생기면 언제든 서비스를 재시작합니다. 라인 비가동 시간대를 -Window로 지정하세요.' }
            Complete-Action 0 "자동 업데이트 등록: \baro\$name ($desc, SYSTEM, 채널 $Channel$(if ($Window) { ", 적용 시간대 $Window" })). 지금 확인: update run"
        }
        'run' {
            if ($Channel) { $script:UpdCfg['channel'] = $Channel }   # 사람이 직접 지정하면 이번 실행만 덮어쓴다
            if ($Window) { [void](Test-InWindow $Window); $script:UpdCfg['window'] = $Window }   # 형식 오류는 받기 전에
            if ($ReportTo) { $script:UpdCfg['report_to'] = $ReportTo }
            if (-not $script:UpdCfg['channel']) { Complete-Action 2 'update install로 등록하거나 -Channel을 지정하세요.' }
            [void][IO.Directory]::CreateDirectory((Join-Path $Root 'baro'))
            try { $ulock = [IO.File]::Open($UpdateLockFile, 'OpenOrCreate', 'ReadWrite', 'None') }
            catch { Complete-Action 30 '다른 자동 업데이트가 실행 중입니다.' }
            $script:UpdState = Read-UpdateState
            $res = $null
            try {
                try {
                    Connect-UpdateSource @([string]$script:UpdCfg['channel'], [string]$script:UpdCfg['report_to'])
                    $res = Invoke-UpdateRun
                } catch {
                    $res = @{ code = 20; message = "자동 업데이트 오류: $($_.Exception.GetType().Name): $($_.Exception.Message)" }
                }
                Write-UpdateReport $res.code $res.message   # 공유 연결을 끊기 전에(같은 NAS의 보고 폴더)
            } finally {
                Disconnect-UpdateSource
            }
            $ulock.Dispose()
            $Result['update'] = [ordered]@{ channel_version = $script:UpdState['channel_version']; channel_seq = $script:UpdState['last_seq']
                manual = $script:UpdState['manual']; holds = $script:UpdState['holds']; paused = [bool]$script:UpdState['paused'] }
            Complete-Action $res.code $res.message
        }
        'status' {
            $st = Read-UpdateState
            $Result['update'] = [ordered]@{ config = $script:UpdCfg; state = $st; running_versions = (Get-RunningVersions) }
            $task = [string](Get-Field $script:UpdCfg 'task' '')
            if ($task) {
                $t = Get-ScheduledTask -TaskPath '\baro\' -TaskName ($task.Split('\')[-1]) -ErrorAction SilentlyContinue
                if ($t) { $info = $t | Get-ScheduledTaskInfo; $Result['update']['task'] = @{ state = [string]$t.State; last_run = [string]$info.LastRunTime; last_result = $info.LastTaskResult } }
            }
            $last = $st['last_result']
            Complete-Action 0 ("자동 업데이트: $(if ($task) { $task } else { '(등록 안 됨)' }) / 채널 $(Get-Field $script:UpdCfg 'channel' '-') / " +
                "채널 버전 $(Get-Field $st 'channel_version' '-') / 마지막 확인 $(Get-Field $st 'last_check' '-')" +
                $(if ($last) { " / 결과 $($last['code']): $($last['message'])" } else { '' }) +
                $(if ($st['paused']) { ' / 일시 정지' } else { '' }) + $(if ($st['manual']) { " / 수동 조치 필요: $($st['manual'])" } else { '' }))
        }
        'pause' {
            $null = Edit-UpdateState { param($s) $s['paused'] = $true }
            Complete-Action 0 '자동 업데이트를 일시 정지했습니다(update resume으로 재개).'
        }
        'resume' {
            $null = Edit-UpdateState { param($s)
                $s['paused'] = $false
                if ($Version) { $s['holds'] = @($s['holds'] | Where-Object { -not (Test-SameVersion $_ $Version) }) }
            }
            Complete-Action 0 ("자동 업데이트를 재개했습니다." + $(if ($Version) { " $Version 보류도 풀었습니다." } else { '' }))
        }
        'uninstall' {
            $task = [string](Get-Field $script:UpdCfg 'task' '')
            if ($task -and -not (Test-IsAdmin)) { Complete-Action 2 '자동 업데이트 해제는 관리자 PowerShell에서 하세요(SYSTEM 작업을 지웁니다).' }
            # 실행 중인 update run이 끝난 뒤에(그 run이 상태 파일을 다시 만들지 않게)
            if (Test-Path -LiteralPath (Join-Path $Root 'baro')) {
                try { $ulock = [IO.File]::Open($UpdateLockFile, 'OpenOrCreate', 'ReadWrite', 'None') }
                catch { Complete-Action 30 '자동 업데이트가 실행 중입니다. 끝난 뒤 다시 실행하세요.' }
            }
            if ($task) { Unregister-ScheduledTask -TaskPath '\baro\' -TaskName ($task.Split('\')[-1]) -Confirm:$false -ErrorAction SilentlyContinue }
            foreach ($f in $UpdateConfigFile, $UpdateCredFile, $UpdateStateFile) { if (Test-Path -LiteralPath $f) { Remove-Item -LiteralPath $f -Force } }
            if (Test-Path -LiteralPath $IncomingDir) { Remove-Item -LiteralPath $IncomingDir -Recurse -Force }
            Complete-Action 0 "자동 업데이트 등록 해제$(if ($task) { ": $task" })."
        }
        default { Complete-Action 2 'update 다음에는 install|run|status|pause|resume|uninstall 중 하나가 필요합니다.' }
    }
}
