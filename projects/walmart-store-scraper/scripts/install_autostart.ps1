# Register logon autostart tasks (run as Administrator)
# Tasks: WalmartPool-API (collect API), WalmartPool-FRP (tunnel)
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install_autostart.ps1
$ErrorActionPreference = 'Stop'
$wd  = Split-Path -Parent $PSScriptRoot
$user = "$env:COMPUTERNAME\Administrator"
$pwsh = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest

$apiScript = Join-Path $wd 'scripts\autostart_api.ps1'
$apiArgs = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $apiScript
$apiAction = New-ScheduledTaskAction -Execute $pwsh -Argument $apiArgs -WorkingDirectory $wd
$apiTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
Register-ScheduledTask -TaskName 'WalmartPool-API' -Action $apiAction -Trigger $apiTrigger -Settings $settings -Principal $principal -Force -Description 'Walmart product pool API (main.py serve), hidden, auto-restart' | Out-Null

$frpScript = Join-Path $wd 'scripts\autostart_frp.ps1'
$frpArgs = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $frpScript
$frpAction = New-ScheduledTaskAction -Execute $pwsh -Argument $frpArgs -WorkingDirectory $wd
$frpTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
try { $frpTrigger.Delay = 'PT30S' } catch { }
Register-ScheduledTask -TaskName 'WalmartPool-FRP' -Action $frpAction -Trigger $frpTrigger -Settings $settings -Principal $principal -Force -Description 'frp client: walmart.hitb.pro:20008 -> 127.0.0.1:8018' | Out-Null

# 看门狗：每 10 分钟自检 API / 导出 / 桥接 / frpc（只补缺，不重复拉起）
$pyw = Join-Path $wd '.venv\Scripts\pythonw.exe'
$watchAction = New-ScheduledTaskAction -Execute $pyw -WorkingDirectory $wd `
    -Argument ('-X utf8 "{0}"' -f (Join-Path $wd 'scripts\watchdog.py'))
$watchTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 10) -RepetitionDuration (New-TimeSpan -Days 3650)
Register-ScheduledTask -TaskName 'WalmartPoolWatchdog' -Action $watchAction -Trigger $watchTrigger `
    -Settings $settings -Principal $principal -Force `
    -Description 'Walmart pool watchdog: health checks every 10 minutes' | Out-Null

# 每周维护：空闲时重启 API（清日志/回收内存）+ WAL checkpoint
$maintAction = New-ScheduledTaskAction -Execute $pyw -WorkingDirectory $wd `
    -Argument ('-X utf8 "{0}"' -f (Join-Path $wd 'scripts\maintenance.py'))
$maintTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 4:00am
Register-ScheduledTask -TaskName 'WalmartPoolMaintenance' -Action $maintAction -Trigger $maintTrigger `
    -Settings $settings -Principal $principal -Force `
    -Description 'Walmart pool weekly maintenance (restart when idle + wal checkpoint)' | Out-Null

foreach ($n in 'WalmartPool-API','WalmartPool-FRP','WalmartPoolWatchdog','WalmartPoolMaintenance') {
    $s = (Get-ScheduledTask -TaskName $n).Settings
    $s.RunOnlyIfIdle = $false
    $s.IdleSettings.StopOnIdleEnd = $false
    $s.DisallowStartIfOnBatteries = $false
    $s.StopIfGoingOnBatteries = $false
    Set-ScheduledTask -TaskName $n -Settings $s | Out-Null
}

Get-ScheduledTask -TaskName 'WalmartPool-API','WalmartPool-FRP','WalmartPoolWatchdog','WalmartPoolMaintenance' |
    Select-Object TaskName,State | Format-Table -AutoSize
