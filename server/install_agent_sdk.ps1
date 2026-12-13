# 工作版（Windows）装“拍小票核对超市网站”要用的 Claude Agent SDK（下载约 100MB，自带 Claude Code）。
# 在 PowerShell 里运行：
#   & "$env:LOCALAPPDATA\NOTE4Work\server\install_agent_sdk.ps1"
# 装在 <安装目录>\addons（更新工作助手时 python 目录会被整个换掉，addons 不动），依赖版本锁成和后端一样的，
# 装完重启后端。另外还要：这台电脑的 Claude Code 用 claude.ai 账号登录（终端里运行 claude，输入 /login），
# Chrome 装 Claude 扩展并登录同一个账号。
# 不用 'Stop'：Windows PowerShell 5.1 会把 pip 往 stderr 写的提示当成错误中断；每一步看退出码
$ErrorActionPreference = 'Continue'
$server = $PSScriptRoot
$root = Split-Path -Parent $server
$py = Join-Path $root 'python\python.exe'
$pyw = Join-Path $root 'python\pythonw.exe'
$addons = Join-Path $root 'addons'
if (-not (Test-Path $py)) { throw "找不到 $py：这个脚本要在工作助手的安装目录里运行（server 文件夹下面）" }

& $py -m pip --version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host '先给自带的 Python 装 pip …'
    & $py -m ensurepip --default-pip
    if ($LASTEXITCODE -ne 0) { throw 'pip 装不上' }
}

# 约束文件不能带 extras（uvicorn[standard]）
$constraints = Join-Path $env:TEMP 'note4-work-constraints.txt'
(Get-Content (Join-Path $server 'requirements-server.txt')) -replace '\[[^\]]*\]', '' | Set-Content -Encoding utf8 $constraints

Write-Host "安装 claude-agent-sdk 到 $addons …"
& $py -m pip install --disable-pip-version-check --upgrade --target $addons -c $constraints 'claude-agent-sdk==0.2.193'
if ($LASTEXITCODE -ne 0) { throw '安装失败（见上面的输出）' }

Write-Host '重启后端 …'
$port = 8780
Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*$server\run_server.py*" } |
    ForEach-Object {
        if ($_.CommandLine -match '--port\s+(\d+)') { $port = [int]$Matches[1] }
        Stop-Process -Id $_.ProcessId -Force
    }
Start-Sleep -Seconds 2
Start-Process -FilePath $pyw -ArgumentList "`"$server\run_server.py`"", '--port', $port -WorkingDirectory $server
Write-Host "装好了。打开 http://127.0.0.1:$port/fridge 上传小票试试。"
