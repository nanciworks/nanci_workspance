# 以独立进程启动采集服务（脱离 agent shell，跨会话存活）
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File scripts/serve_detached.ps1
$ErrorActionPreference = 'Stop'
$wd  = Split-Path -Parent $PSScriptRoot
$py  = Join-Path $wd '.venv\Scripts\python.exe'
$log = Join-Path $wd 'logs\serve_detached.log'
New-Item -ItemType Directory -Force -Path (Join-Path $wd 'logs') | Out-Null

$env:WALMART_HTTP_WORKERS     = '16'
$env:WALMART_API_WORKERS      = '2'
$env:WALMART_GATE_REQUIRE_GPU = '0'
$env:WALMART_SERVE_WORKER     = '1'
# 每 IP 最小复用间隔：16 worker 下 45s 比 30s 显著降低验证码率（实测 30s 时 5 段集中封禁）
$env:WALMART_IP_REUSE_INTERVAL_SECONDS = '45'

# 已在跑就不重复启动
$existing = Get-NetTCPConnection -LocalPort 8018 -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    Write-Output ("already listening pid=" + ($existing.OwningProcess -join ','))
    exit 0
}

Start-Process -FilePath $py -ArgumentList 'main.py','serve' `
    -WorkingDirectory $wd -WindowStyle Hidden `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err"
Start-Sleep -Seconds 9
try {
    $h = (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8018/health/ready).Content
    Write-Output ("ready: " + $h)
} catch {
    Write-Output ("HEALTH_FAIL: " + $_.Exception.Message + "  见 " + $log + ".err")
    exit 1
}
