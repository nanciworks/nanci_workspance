# Logon autostart + self-healing supervisor for the collect API.
# Task: WalmartPool-API
# Manual: powershell -NoProfile -ExecutionPolicy Bypass -File scripts/autostart_api.ps1
$ErrorActionPreference = 'Continue'
$wd  = Split-Path -Parent $PSScriptRoot
$py  = Join-Path $wd '.venv\Scripts\python.exe'
$logDir = Join-Path $wd 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Test-Api {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 http://127.0.0.1:8018/health/ready
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

while ($true) {
    $existing = Get-NetTCPConnection -LocalPort 8018 -State Listen -ErrorAction SilentlyContinue
    if ($existing) {
        # Someone else already owns the port (manual start / previous run) - do not double start.
        Write-Output ("port 8018 busy pid=" + ($existing.OwningProcess -join ','))
        Start-Sleep -Seconds 60
        continue
    }

    Write-Output ("[" + (Get-Date -Format s) + "] starting api")
    $out = Join-Path $logDir 'api_stdout.log'
    $err = Join-Path $logDir 'api_stderr.log'
    # 重定向文件每次启动会重建；重启前把超限的旧日志挪走，避免无限增长
    foreach ($f in @($out, $err)) {
        if ((Test-Path $f) -and ((Get-Item $f).Length -gt 20MB)) {
            Move-Item -Force $f ($f + '.1')
        }
    }
    $p = Start-Process -FilePath $py -ArgumentList 'main.py','serve' -WorkingDirectory $wd `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $out -RedirectStandardError $err

    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 2
        if ($p.HasExited) { break }
        if (Test-Api) { Write-Output ("[" + (Get-Date -Format s) + "] api ready pid=" + $p.Id); break }
    }

    if (-not $p.HasExited) { $p.WaitForExit() }
    Write-Output ("[" + (Get-Date -Format s) + "] api exited code=" + $p.ExitCode + ", restart in 10s")
    Start-Sleep -Seconds 10
}
