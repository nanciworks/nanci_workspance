# 每日维护：停服 → 清理过期任务/结果 → 重启（配合 Windows 计划任务）
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File scripts/cleanup_daily.ps1 [-Days 30]
param([int]$Days = 30)
$ErrorActionPreference = 'Stop'
$wd = Split-Path -Parent $PSScriptRoot
$py = Join-Path $wd '.venv\Scripts\python.exe'
$log = Join-Path $wd 'logs\cleanup.log'
New-Item -ItemType Directory -Force -Path (Join-Path $wd 'logs') | Out-Null

$cut = (Get-Date).AddDays(-$Days).ToString('yyyy-MM-dd')

# 1) 停服务（若在跑）
$conn = Get-NetTCPConnection -LocalPort 8018 -State Listen -ErrorAction SilentlyContinue
if ($conn) {
    $pids = $conn | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($p in $pids) { Stop-Process -Id $p -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
}

# 2) 清理（脚本自带停机检查、备份与 --yes 确认）
& $py (Join-Path $wd 'scripts\cleanup.py') --tasks-before $cut --results --vacuum --yes *>> $log

# 3) 重启服务
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $wd 'scripts\serve_detached.ps1') *>> $log
Write-Output ("cleanup done, before=" + $cut)
