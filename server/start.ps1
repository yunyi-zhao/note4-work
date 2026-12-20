# 开发用：启动后端（数据在 server\data），监听 0.0.0.0:8781，本机浏览器打开 http://127.0.0.1:8781
param([switch]$NoBrowser, [int]$Port = 8781)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { throw "Python venv not found at $py (see README: 安装)" }
$busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($busy) {
    $owner = (Get-Process -Id $busy.OwningProcess -ErrorAction SilentlyContinue).ProcessName
    throw "Port $Port is already in use by '$owner' (PID $($busy.OwningProcess))."
}
$env:PYTHONUTF8 = '1'
$env:FRIDGE_PORT = "$Port"
$env:FRIDGE_PROFILE = 'work'
if (-not $NoBrowser) { Start-Job { param($p) Start-Sleep 2; Start-Process "http://127.0.0.1:$p" } -ArgumentList $Port | Out-Null }
Push-Location $root
try { & $py -m uvicorn app.main:app --host 0.0.0.0 --port $Port } finally { Pop-Location }
