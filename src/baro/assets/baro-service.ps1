# baro-service.ps1 — baro-apply.ps1이 dot-source한다(단독 실행하지 않음). PowerShell 5.1.
# 서버 모드: 작업 스케줄러 + 번들의 감독기(app\__baro_service__.py). 예약 작업: 같은 감독기의 once 모드.
#
#   baro-apply.cmd service install   -Root C:\apps\api [-Account NetworkService|LocalService|SYSTEM|Interactive|<로컬 사용자>] [-FirewallPort 8000]
#   baro-apply.cmd service start|stop|status|uninstall -Root C:\apps\api
#   baro-apply.cmd service run       -Root C:\apps\api      (관리자 권한 없이 콘솔에서 실행, Ctrl+C로 정지)
#   baro-apply.cmd schedule install  -Root C:\apps\train (-Daily 02:00 | -EveryMinutes 60 | -AtStartup) [-Account ...]
#   baro-apply.cmd schedule status|uninstall -Root C:\apps\train
#
# 계정: NetworkService(기본, 네트워크에는 PC 계정으로 접근) / LocalService(네트워크 익명) / SYSTEM /
#       Interactive(로그인한 이 사용자, 로그인해 있을 때만. 관리자 권한 불필요) / 로컬 사용자(암호는 대화형 입력).
# 서비스 계정을 쓰면 install이 앱 루트 권한을 강화한다: 루트·releases·baro는 관리자·SYSTEM 전체, 서비스 계정·Users 읽기,
# data·logs·run은 관리자·SYSTEM 전체, 서비스 계정 수정, Users 접근 없음.

$RunDir = Join-Path $Root 'run'
$ServiceStateFile = Join-Path $Root 'baro\service.json'
$WellKnown = @{ 'NetworkService' = @{ user = 'NT AUTHORITY\NETWORK SERVICE'; sid = 'S-1-5-20' }
    'LocalService' = @{ user = 'NT AUTHORITY\LOCAL SERVICE'; sid = 'S-1-5-19' }
    'SYSTEM' = @{ user = 'NT AUTHORITY\SYSTEM'; sid = 'S-1-5-18' } }

function Test-Admin {
    $p = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-InstalledManifest {
    $cur = Read-Current
    if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다. 먼저 install을 하세요.' }
    return Read-Manifest (Join-Path $Releases $cur)
}

function Get-TaskName([string]$Kind) {
    $app = [string](Get-Field (Get-InstalledManifest) 'app_id' 'app')
    $h = (Get-BytesSha256Hex ([Text.Encoding]::UTF8.GetBytes($Root.ToLowerInvariant()))).Substring(0, 8)
    if ($Kind -eq 'job') { return "$app-$h-job" }
    if ($Kind -eq 'update') { return "$app-$h-update" }
    return "$app-$h"
}

function Read-ServiceState {
    if (-not (Test-Path -LiteralPath $ServiceStateFile)) { return @{} }
    $m = ConvertFrom-JsonBytes ([IO.File]::ReadAllBytes($ServiceStateFile))
    $o = @{}; foreach ($k in $m.Keys) { $o[$k] = $m[$k] }
    return $o
}

function Save-ServiceState($State) { Set-FileAtomic $ServiceStateFile (ConvertTo-Json -InputObject $State -Depth 5) }

function Read-RunState([string]$Name) {
    $p = Join-Path $RunDir $Name
    if (-not (Test-Path -LiteralPath $p)) { return $null }
    # 감독기가 이 파일을 os.replace로 바꾸는 순간과 겹쳐도 그쪽이 실패하지 않게 삭제 공유(FILE_SHARE_DELETE)로 연다
    try {
        $fs = [IO.File]::Open($p, 'Open', 'Read', [IO.FileShare]'ReadWrite, Delete')
        try { $ms = New-Object IO.MemoryStream; $fs.CopyTo($ms) } finally { $fs.Dispose() }
        return ConvertFrom-JsonBytes $ms.ToArray()
    } catch { return $null }
}

function Get-SupervisorProcess {
    # run\service.json의 pid가 살아 있고 이 루트의 번들 python이면 그 프로세스
    $st = Read-RunState 'service.json'
    if (-not $st) { return $null }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$([int](Get-Field $st 'pid' 0))" -ErrorAction SilentlyContinue
    if ($proc -and $proc.ExecutablePath -and $proc.ExecutablePath.ToLowerInvariant().StartsWith((Join-Path $Releases '').ToLowerInvariant())) { return $proc }
    return $null
}

function Resolve-Account([string]$Account) {
    if (-not $Account) { $Account = 'NetworkService' }
    if ($WellKnown.ContainsKey($Account)) {
        $w = $WellKnown[$Account]
        return @{ name = $Account; sid = $w.sid; harden = $true
            principal = (New-ScheduledTaskPrincipal -UserId $w.user -LogonType ServiceAccount -RunLevel Limited) }
    }
    if ($Account -eq 'Interactive') {
        $me = [Security.Principal.WindowsIdentity]::GetCurrent()
        return @{ name = 'Interactive'; sid = $me.User.Value; harden = $false
            principal = (New-ScheduledTaskPrincipal -UserId $me.Name -LogonType Interactive -RunLevel Limited) }
    }
    # 로컬·도메인 사용자: 암호는 평문 인자로 받지 않고 대화형으로만
    $cred = Get-Credential -UserName $Account -Message "baro 서비스를 실행할 계정 $Account 의 암호"
    if (-not $cred) { Complete-Action 2 '암호 입력이 취소됐습니다.' }
    $sid = (New-Object Security.Principal.NTAccount($cred.UserName)).Translate([Security.Principal.SecurityIdentifier]).Value
    return @{ name = $cred.UserName; sid = $sid; harden = $true; credential = $cred }
}

function Invoke-Icacls([string[]]$IcaclsArgs) {
    $out = & icacls.exe @IcaclsArgs 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) { Complete-Action 20 "권한 설정 실패(icacls $($IcaclsArgs -join ' ')): $out" }
}

function Set-RootAcl([string]$Sid) {
    # 일반 사용자가 쓸 수 있는 폴더를 서비스 계정으로 실행하면 권한 상승 통로가 된다 → 상속을 끊고 다시 준다.
    $admins = '*S-1-5-32-544'; $system = '*S-1-5-18'; $users = '*S-1-5-32-545'; $svc = "*$Sid"
    Assert-NoReparsePoints @('data', 'logs', 'run')   # 서비스 계정이 쓰는 폴더에 심은 링크로 관리자의 icacls가 다른 곳을 바꾸지 않게
    Invoke-Icacls @($Root, '/setowner', $admins, '/T', '/C', '/Q')
    Invoke-Icacls @($Root, '/inheritance:r', '/grant:r', "${admins}:(OI)(CI)F", "${system}:(OI)(CI)F",
        "${svc}:(OI)(CI)RX", "${users}:(OI)(CI)RX", '/Q')
    # 직접 걸린 다른 계정 항목은 /grant:r이 남긴다(하위로 다시 상속됨) → 허용 목록 밖은 지운다
    Remove-OtherAces $Root @('S-1-5-32-544', 'S-1-5-18', $Sid, 'S-1-5-32-545')
    $private = @('data', 'logs', 'run')
    foreach ($item in Get-ChildItem -LiteralPath $Root -Force) {
        if ($private -contains $item.Name) { continue }
        Invoke-Icacls @($item.FullName, '/reset', '/T', '/C', '/Q')   # 루트 ACL을 그대로 상속
    }
    foreach ($d in $private) {
        $p = Join-Path $Root $d
        if (-not (Test-Path -LiteralPath $p)) { [void][IO.Directory]::CreateDirectory($p) }
        Invoke-Icacls @($p, '/inheritance:r', '/grant:r', "${admins}:(OI)(CI)F", "${system}:(OI)(CI)F", "${svc}:(OI)(CI)M", '/Q')
        # GUI 기준 강화(install)가 남긴 Users 수정 등, 서비스 계정·관리자 외 항목은 모두 지운다
        Remove-OtherAces $p @('S-1-5-32-544', 'S-1-5-18', $Sid)
        Get-ChildItem -LiteralPath $p -Force | ForEach-Object { Invoke-Icacls @($_.FullName, '/reset', '/T', '/C', '/Q') }
    }
}

function Assert-ServiceRoot($Acct) {
    if ($Acct.name -ne 'Interactive' -and -not (Test-Admin)) {
        Complete-Action 2 "서비스 계정($($Acct.name))으로 등록하려면 관리자 PowerShell에서 실행하세요. 관리자 권한 없이 쓰려면 -Account Interactive(로그인해 있을 때만)."
    }
    $profiles = [IO.Path]::GetFullPath((Join-Path $env:SystemDrive 'Users')).TrimEnd('\') + '\'
    if ($Acct.harden -and ($Root + '\').StartsWith($profiles, [StringComparison]::OrdinalIgnoreCase)) {
        Complete-Action 2 "사용자 프로필 아래($Root)는 서비스 루트로 쓰지 않습니다. C:\Program Files\<앱> 또는 C:\ProgramData\<앱>으로 옮겨 설치하세요."
    }
    if ($Acct.harden) {
        # 루트 자체를 강화해도, 상위 폴더 이름을 바꾸고 같은 경로에 가짜 트리를 만들면 작업이 그 파일을 실행한다
        $anc = Find-RenamableAncestor $Root -SkipSelf   # 루트는 곧 Set-RootAcl로 강화
        if ($anc) {
            Complete-Action 20 ("다른 계정이 '$anc' 폴더의 이름을 바꾸거나 지울 수 있어, 같은 경로에 가짜 앱 폴더를 만들면 서비스 계정이 그 파일을 실행합니다. " +
                "앱 루트를 C:\Program Files\<앱>이나 C:\ProgramData\<앱>으로 옮기거나, 관리자 PowerShell에서 그 폴더의 권한을 강화하세요: " +
                "icacls `"$anc`" /inheritance:r /grant:r *S-1-5-32-544:(OI)(CI)F *S-1-5-18:(OI)(CI)F *S-1-5-32-545:(OI)(CI)RX")
        }
    }
}

function Register-BaroTask([string]$Kind, $Acct, $Triggers) {
    $name = Get-TaskName $Kind
    $script = if ($Kind -eq 'job') { 'launch-job.cmd' } else { 'launch-service.cmd' }
    $action = New-ScheduledTaskAction -Execute $env:ComSpec -Argument "/c `"$(Join-Path $Root $script)`"" -WorkingDirectory $Root
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -Priority 5
    $common = @{ TaskName = $name; TaskPath = '\baro\'; Action = $action; Trigger = $Triggers; Settings = $settings
        Description = "baro $Kind : $Root"; Force = $true }
    if ($Acct.credential) {
        $null = Register-ScheduledTask @common -User $Acct.credential.UserName -Password $Acct.credential.GetNetworkCredential().Password -RunLevel Limited
    } else {
        $null = Register-ScheduledTask @common -Principal $Acct.principal
    }
    return $name
}

function Wait-SupervisorRunning([datetime]$Since, [int]$TimeoutSec = 30) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    do {
        $st = Read-RunState 'service.json'
        if ($st -and [string](Get-Field $st 'status' '') -eq 'running' -and (Get-SupervisorProcess)) {
            $t = [datetime]::MinValue
            if ([datetime]::TryParseExact([string](Get-Field $st 'updated' ''), 'yyyy-MM-dd HH:mm:ss', $null, 'None', [ref]$t) -and
                $t -ge $Since.AddSeconds(-1)) { return $st }
        }
        Start-Sleep -Milliseconds 300
    } while ((Get-Date) -lt $deadline)
    return $null
}

function Test-HealthUrl([string]$Url, [int]$TimeoutSec, $Range) {
    # IE 엔진(Invoke-WebRequest)·시스템 프록시를 쓰지 않는다. 4xx·5xx는 예외의 응답에서 코드를 읽는다.
    $deadline = (Get-Date).AddSeconds($TimeoutSec); $last = '응답 없음'
    do {
        $req = [Net.HttpWebRequest]::Create($Url)
        $req.Proxy = $null; $req.Timeout = 3000; $req.AllowAutoRedirect = $false; $req.KeepAlive = $false
        $resp = $null
        try { $resp = $req.GetResponse() }
        catch [Net.WebException] { $resp = $_.Exception.Response; if (-not $resp) { $last = $_.Exception.Message } }
        if ($resp) {
            $code = [int]$resp.StatusCode; $resp.Dispose()
            if ($code -ge [int]$Range[0] -and $code -le [int]$Range[1]) { return @{ ok = $true; detail = "HTTP $code" } }
            $last = "HTTP $code"
        }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    return @{ ok = $false; detail = $last }
}

function Start-AppService([string]$Ver) {
    # 작업을 시작하고 감독기가 뜰 때까지 기다린 뒤, health_url이 있으면 확인한다.
    $svc = Get-Field (Read-Manifest (Join-Path $Releases $Ver)) 'service' @{}
    if (-not (Get-SupervisorProcess)) {   # 이미 돌고 있으면 새로 띄우지 않고 상태만 확인(start를 두 번 해도 성공)
        $since = Get-Date
        Start-ScheduledTask -TaskPath '\baro\' -TaskName (Get-TaskName 'service')
        if (-not (Wait-SupervisorRunning $since 30)) {
            return @{ ok = $false; detail = '30초 안에 감독기가 시작되지 않았습니다(logs\supervisor.log, 작업 스케줄러 기록 확인).' }
        }
    }
    $url = [string](Get-Field $svc 'health_url' '')
    if (-not $url) { return @{ ok = $true; detail = '감독기 시작(health_url 없음)' } }
    return Test-HealthUrl $url ([int](Get-Field $svc 'health_timeout' 60)) (Get-Field $svc 'health_status' @(200, 399))
}

function Stop-AppService {
    # 정상 종료 요청(nonce) → 감독기 종료 대기 → 안 되면 작업 중지와 감독기 강제 종료(Job이 자식 트리를 함께 끝낸다).
    $proc = Get-SupervisorProcess
    if (-not $proc) { try { Stop-ScheduledTask -TaskPath '\baro\' -TaskName (Get-TaskName 'service') -ErrorAction Stop } catch { }; return '실행 중이 아님' }
    $st = Read-RunState 'service.json'
    $svc = Get-Field (Get-InstalledManifest) 'service' @{}
    $timeout = [int](Get-Field $svc 'stop_timeout' 20) + 10
    Set-FileAtomic (Join-Path $RunDir 'stop.request') (@{ nonce = [string](Get-Field $st 'nonce' '') } | ConvertTo-Json -Compress)
    $deadline = (Get-Date).AddSeconds($timeout)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $proc.ProcessId -ErrorAction SilentlyContinue)) { return '정상 종료' }
        Start-Sleep -Milliseconds 300
    }
    try { Stop-ScheduledTask -TaskPath '\baro\' -TaskName (Get-TaskName 'service') -ErrorAction Stop } catch { }
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    Add-Warning "감독기가 $timeout 초 안에 끝나지 않아 강제로 종료했습니다."
    return '강제 종료'
}

function Test-ServiceInstalled {
    $s = Read-ServiceState
    return ([string](Get-Field $s 'service_task' '')) -ne ''
}

function Test-JobRunning {
    # 예약 작업(학습)이 run\job.lock을 잡고 있으면 OS 잠금이 걸려 있다
    $p = Join-Path $RunDir 'job.lock'
    if (-not (Test-Path -LiteralPath $p)) { return $false }
    try { $fs = [IO.File]::Open($p, 'Open', 'ReadWrite', 'ReadWrite'); try { $fs.Lock(0, 1); $fs.Unlock(0, 1); return $false } catch { return $true } finally { $fs.Dispose() } }
    catch { return $true }
}

function Open-MaintenanceLock {
    # apply 동안 배타로 연다. apply가 죽으면 OS가 닫아 주므로, 다음 감시 트리거(최대 5분)에 서비스가 돌아온다.
    if (-not (Test-Path -LiteralPath $RunDir)) { [void][IO.Directory]::CreateDirectory($RunDir) }
    return [IO.File]::Open((Join-Path $RunDir 'maintenance.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
}

function Invoke-PreStart([string]$Ver, $Args2) {
    # 새 버전 폴더에서 관리 명령(예: migrate)을 관리자 권한으로 실행. 출력은 logs\pre_start-<시각>.log
    $rel = Join-Path $Releases $Ver
    $log = Join-Path $LogDir ("pre_start-{0}.log" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = Join-Path $rel 'runtime\python.exe'
    $quoted = @($Args2 | ForEach-Object { if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ } })
    $psi.Arguments = (Get-PyFlags $rel) + "-B `"$(Join-Path $rel 'app\__baro_cmd__.py')`" " + ($quoted -join ' ')
    $psi.WorkingDirectory = Join-Path $Root 'data'
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true; $psi.RedirectStandardError = $true
    $psi.EnvironmentVariables['BARO_DATA'] = Join-Path $Root 'data'
    $p = [Diagnostics.Process]::Start($psi)
    $errTask = $p.StandardError.ReadToEndAsync(); $outTask = $p.StandardOutput.ReadToEndAsync()
    $p.WaitForExit()
    [IO.File]::WriteAllText($log, $outTask.Result + $errTask.Result, (New-Object Text.UTF8Encoding $false))
    $tail = ($outTask.Result + $errTask.Result).Trim()
    if ($tail.Length -gt 600) { $tail = $tail.Substring($tail.Length - 600) }
    return @{ ok = ($p.ExitCode -eq 0); detail = "pre_start($($Args2 -join ' ')) 종료 코드 $($p.ExitCode). 기록: $log`n$tail" }
}

function Invoke-ServiceSwitch([string]$From, [string]$To, [bool]$RunPreStart, [bool]$SchemaUp) {
    # 서비스가 등록된 루트에서 apply·rollback의 전환: 정지 → (pre_start) → 전환 → 시작 → health → 실패 시 되돌림.
    # 반환: 결과 설명. 실패하면 Complete-Action 19로 끝난다.
    $mlock = Open-MaintenanceLock
    $stopped = Stop-AppService
    if ($RunPreStart) {
        $pre = @(Get-Field (Get-Field (Read-Manifest (Join-Path $Releases $To)) 'service' @{}) 'pre_start' @())
        if ($pre.Count) {
            $r = Invoke-PreStart $To $pre
            if (-not $r.ok) {
                if ($SchemaUp) {
                    $mlock.Dispose()
                    Complete-Action 19 "pre_start 실패. 데이터 형식이 올라가는 업데이트라 DB가 일부 바뀌었을 수 있어 서비스를 멈춘 채로 둡니다(현재 $From 유지). 데이터를 확인한 뒤 수동으로 조치하세요. $($r.detail)"
                }
                $mlock.Dispose()
                $old = Start-AppService $From
                Complete-Action 19 "pre_start 실패로 적용하지 않았습니다(현재 $From 다시 시작: $($old.detail)). $($r.detail)"
            }
            Add-Warning $r.detail
        }
    }
    Switch-Current $From $To
    Write-RootLauncher
    $mlock.Dispose()
    $h = Start-AppService $To
    if ($h.ok) { return "서비스 재시작($stopped → $($h.detail))." }
    # 새 버전이 상태 확인을 통과하지 못함
    if ($SchemaUp) {
        Complete-Action 19 "새 버전 $To 의 상태 확인 실패($($h.detail)). 데이터 형식이 올라간 업데이트라 자동으로 되돌리지 않았습니다. 로그를 확인하세요."
    }
    $mlock = Open-MaintenanceLock
    [void](Stop-AppService)
    Switch-Current $To $From
    Write-RootLauncher
    $mlock.Dispose()
    $old = Start-AppService $From
    $Result.to = $From
    $Result['rolled_back'] = [ordered]@{ failed = $To; reason = $h.detail; previous_health = $old.detail; previous_ok = $old.ok }
    Complete-Action 19 "새 버전 $To 의 상태 확인 실패($($h.detail))로 $From 으로 되돌렸습니다(이전 버전 상태 확인: $($old.detail))."
}

# ---------------------------------------------------------------- 명령

function Invoke-ServiceAction {
    $lock = $null
    switch ($Op) {
        'install' {
            $m = Get-InstalledManifest
            if ([string](Get-Field $m 'profile' '') -ne 'service') { Add-Warning "이 앱의 profile은 $(Get-Field $m 'profile' '') 입니다(서비스는 보통 service)." }
            if (-not (Test-Path -LiteralPath (Join-Path (Join-Path $Releases (Read-Current)) 'app\__baro_service__.py'))) {
                Complete-Action 17 '현재 버전 번들에 감독기(app\__baro_service__.py)가 없습니다. [tool.baro] profile = "service"로 다시 빌드하세요.'
            }
            $acct = Resolve-Account $Account
            Assert-ServiceRoot $acct
            $lock = Open-Lock
            if (Get-SupervisorProcess) {   # 재설치(계정·설정 변경): 기존 감독기를 정상 정지한 뒤 새 설정으로 시작
                Add-Warning "실행 중이던 서비스를 정지하고 다시 등록합니다($(Stop-AppService))."
            }
            Write-RootLauncher
            if ($acct.harden) { Set-RootAcl $acct.sid }
            $triggers = @((New-ScheduledTaskTrigger -AtStartup),
                (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)))
            if ($acct.name -eq 'Interactive') { $triggers = @((New-ScheduledTaskTrigger -AtLogOn -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name)), $triggers[1]) }
            $name = Register-BaroTask 'service' $acct $triggers
            $state = Read-ServiceState
            $state['service_task'] = "\baro\$name"; $state['account'] = $acct.name; $state['installed'] = (Get-Date).ToString('o')
            if ($FirewallPort) {
                if (-not (Test-Admin)) { Add-Warning '방화벽 규칙은 관리자 권한이 필요해 만들지 않았습니다.' }
                else {
                    Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
                    $null = New-NetFirewallRule -Name $name -DisplayName "baro $name (TCP $FirewallPort)" -Group 'baro' -Direction Inbound `
                        -Protocol TCP -LocalPort $FirewallPort -Action Allow -Profile Domain, Private
                    $state['firewall_rule'] = $name; $state['firewall_port'] = $FirewallPort
                }
            }
            Save-ServiceState $state
            $pre = @(Get-Field (Get-Field $m 'service' @{}) 'pre_start' @())
            if ($pre.Count) {   # 첫 시작 전에도(예: 빈 DB에 migrate)
                $r = Invoke-PreStart (Read-Current) $pre
                if (-not $r.ok) { $lock.Dispose(); Complete-Action 19 "서비스는 등록했지만 pre_start가 실패해 시작하지 않았습니다. $($r.detail)" }
                Add-Warning $r.detail
            }
            $lock.Dispose()
            $h = Start-AppService (Read-Current)
            $Result['service'] = $state
            if (-not $h.ok) { Complete-Action 19 "서비스를 등록했지만 시작 확인에 실패했습니다: $($h.detail)" }
            Complete-Action 0 "서비스 등록·시작: \baro\$name (계정 $($acct.name), $($h.detail))."
        }
        'start' {
            if (-not (Test-ServiceInstalled)) { Complete-Action 17 '등록된 서비스가 없습니다(service install).' }
            $h = Start-AppService (Read-Current)
            if (-not $h.ok) { Complete-Action 19 "서비스 시작 확인 실패: $($h.detail)" }
            Complete-Action 0 "서비스 시작($($h.detail))."
        }
        'stop' {
            if (-not (Test-ServiceInstalled)) { Complete-Action 17 '등록된 서비스가 없습니다.' }
            $lock = Open-Lock
            $r = Stop-AppService
            $lock.Dispose()
            Complete-Action 0 "서비스 정지($r). 다음 부팅이나 감시 트리거(5분)에 다시 시작됩니다. 계속 멈춰 두려면 service uninstall."
        }
        'status' {
            $state = Read-ServiceState
            $Result['service'] = $state
            $Result['supervisor'] = Read-RunState 'service.json'
            $Result['running'] = [bool](Get-SupervisorProcess)
            $task = [string](Get-Field $state 'service_task' '')
            if ($task) {
                $t = Get-ScheduledTask -TaskPath '\baro\' -TaskName ($task.Split('\')[-1]) -ErrorAction SilentlyContinue
                if ($t) {
                    $i = $t | Get-ScheduledTaskInfo
                    $Result['task'] = [ordered]@{ state = [string]$t.State; last_run = [string]$i.LastRunTime; last_result = $i.LastTaskResult }
                }
            }
            $log = Get-ChildItem -LiteralPath $LogDir -Filter 'service-*.log' -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
            if ($log) { $Result['log_tail'] = @(Get-Content -LiteralPath $log.FullName -Tail 10 -Encoding UTF8) }
            if (-not $Json) {
                Write-Host "서비스: $(if ($task) { "$task (계정 $(Get-Field $state 'account' ''))" } else { '(등록 안 됨)' })"
                Write-Host "실행 중: $($Result['running'])  작업 상태: $(if ($Result['task']) { $Result.task.state } else { '-' })"
                if ($Result['supervisor']) { Write-Host "감독기: $(Get-Field $Result.supervisor 'status' '') / 버전 $(Get-Field $Result.supervisor 'version' '') / 재시작 $(Get-Field $Result.supervisor 'restarts' 0)회" }
                if ($Result['log_tail']) { Write-Host '최근 로그:'; $Result.log_tail | ForEach-Object { Write-Host "  $_" } }
                exit 0
            }
            Complete-Action 0 'service status'
        }
        'uninstall' {
            $state = Read-ServiceState
            $task = [string](Get-Field $state 'service_task' '')
            if (-not $task) { Complete-Action 17 '등록된 서비스가 없습니다.' }
            $lock = Open-Lock
            [void](Stop-AppService)
            Unregister-ScheduledTask -TaskPath '\baro\' -TaskName ($task.Split('\')[-1]) -Confirm:$false -ErrorAction SilentlyContinue
            $fw = [string](Get-Field $state 'firewall_rule' '')
            if ($fw) { Get-NetFirewallRule -Name $fw -ErrorAction SilentlyContinue | Remove-NetFirewallRule }
            foreach ($k in 'service_task', 'account', 'installed', 'firewall_rule', 'firewall_port') { $state.Remove($k) }
            Save-ServiceState $state
            $lock.Dispose()
            Complete-Action 0 "서비스 등록 해제: $task (앱 파일과 폴더 권한은 그대로 둡니다)."
        }
        'run' {
            $cur = Read-Current
            if (-not $cur) { Complete-Action 17 '설치되지 않은 앱 루트입니다.' }
            $rel = Join-Path $Releases $cur
            Write-Host "감독기를 콘솔에서 실행합니다(Ctrl+C로 정지): $(Get-Field (Get-InstalledManifest) 'app_id' '') $cur"
            $fl = @((Get-PyFlags $rel).Split(' ', [StringSplitOptions]::RemoveEmptyEntries))
            & (Join-Path $rel 'runtime\python.exe') @fl -B (Join-Path $rel 'app\__baro_service__.py') foreground
            exit $LASTEXITCODE
        }
        default { Complete-Action 2 "service 다음에는 install|start|stop|status|uninstall|run 중 하나가 필요합니다." }
    }
}

function Invoke-ScheduleAction {
    switch ($Op) {
        'install' {
            $acct = Resolve-Account $Account
            Assert-ServiceRoot $acct
            if (-not (Test-Path -LiteralPath (Join-Path (Join-Path $Releases (Read-Current)) 'app\__baro_service__.py'))) {
                Complete-Action 17 '현재 버전 번들에 감독기가 없습니다. [tool.baro] profile = "job"으로 다시 빌드하세요.'
            }
            if ($Daily) {
                $at = [datetime]::ParseExact($Daily, 'HH:mm', $null)
                $trigger = New-ScheduledTaskTrigger -Daily -At $at; $desc = "매일 $Daily"
            } elseif ($EveryMinutes -gt 0) {
                $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes); $desc = "$EveryMinutes 분마다"
            } elseif ($AtStartup) {
                $trigger = New-ScheduledTaskTrigger -AtStartup; $desc = '부팅 시'
            } else { Complete-Action 2 '-Daily HH:mm, -EveryMinutes N, -AtStartup 중 하나가 필요합니다.' }
            $lock = Open-Lock
            Write-RootLauncher
            if ($acct.harden) { Set-RootAcl $acct.sid }
            $name = Register-BaroTask 'job' $acct @($trigger)
            $state = Read-ServiceState
            $state['job_task'] = "\baro\$name"; $state['job_account'] = $acct.name; $state['job_trigger'] = $desc
            Save-ServiceState $state
            $lock.Dispose()
            Complete-Action 0 "예약 작업 등록: \baro\$name ($desc, 계정 $($acct.name)). 이미 실행 중이면 그 회차는 건너뜁니다."
        }
        'status' {
            $state = Read-ServiceState
            $Result['schedule'] = $state
            $Result['last_job'] = Read-RunState 'last-job.json'
            $Result['job_running'] = (Test-JobRunning)
            Complete-Action 0 "예약 작업: $(Get-Field $state 'job_task' '(등록 안 됨)') / 실행 중: $($Result['job_running'])"
        }
        'uninstall' {
            $state = Read-ServiceState
            $task = [string](Get-Field $state 'job_task' '')
            if (-not $task) { Complete-Action 17 '등록된 예약 작업이 없습니다.' }
            Unregister-ScheduledTask -TaskPath '\baro\' -TaskName ($task.Split('\')[-1]) -Confirm:$false -ErrorAction SilentlyContinue
            foreach ($k in 'job_task', 'job_account', 'job_trigger') { $state.Remove($k) }
            Save-ServiceState $state
            Complete-Action 0 "예약 작업 등록 해제: $task"
        }
        default { Complete-Action 2 "schedule 다음에는 install|status|uninstall 중 하나가 필요합니다." }
    }
}
