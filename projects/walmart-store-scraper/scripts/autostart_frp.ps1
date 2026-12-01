# Logon autostart + self-healing supervisor for the frp client.
# Task: WalmartPool-FRP
# Manual: powershell -NoProfile -ExecutionPolicy Bypass -File scripts/autostart_frp.ps1
$ErrorActionPreference = 'Continue'
$wd  = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $wd 'frp-tunnel\frp\frpc.exe'
$cfg = Join-Path $wd 'frp-tunnel\frp\frpc.toml'
$logDir = Join-Path $wd 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$started = $false
while ($true) {
    # Only treat our own config as "already running" (another frpc may serve other domains).
    $running = Get-CimInstance Win32_Process -Filter "Name='frpc.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($cfg) }
    if ($running) {
        if (-not $started) {
            Write-Output ("frpc already running pid=" + ($running.ProcessId -join ','))
            $started = $true
        }
        Start-Sleep -Seconds 30
        continue
    }

    Write-Output ("[" + (Get-Date -Format s) + "] starting frpc")
    $p = Start-Process -FilePath $exe -ArgumentList '-c', $cfg -WorkingDirectory (Split-Path -Parent $cfg) `
        -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $logDir 'frpc.log') `
        -RedirectStandardError  (Join-Path $logDir 'frpc_err.log')

    Start-Sleep -Seconds 8
    if (-not $p.HasExited) { $p.WaitForExit() }
    Write-Output ("[" + (Get-Date -Format s) + "] frpc exited code=" + $p.ExitCode + ", restart in 10s")
    Start-Sleep -Seconds 10
}
