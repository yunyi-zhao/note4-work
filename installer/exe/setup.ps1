# NOTE4 移动工作助手安装程序（NOTE4MobileSetup.exe 解压后运行的就是这个脚本；不用联网，Python 和依赖都在 payload.zip 里）。
# 再运行一次新版本 = 升级，数据保留。
#
# 双系统笔记本：数据（待办、计划、备忘、设置和 key、配对密钥）放在 Windows 和 Ubuntu 共用的数据文件夹里，
# 默认是非系统 NTFS 分区（D: 之类）上的 NOTE4Mobile，没有的话用 C:\NOTE4Mobile。Ubuntu 那边挂载这个分区、
# 装的时候选同一个文件夹，设备就只用配对一次。为了让 Ubuntu 能写这个分区，会关掉 Windows 的“快速启动”。
#
#   -Dest <目录>     程序装到哪（默认 %LOCALAPPDATA%\NOTE4Mobile）
#   -Data <目录>     共用的数据文件夹（不给就问；升级时沿用上次的）
#   -Port 8781       后端端口
#   -ImportWork <文件>  旧工作版的 fridge.db，只导入到全新的移动库
#   -KeepFastStartup 不关快速启动
#   -NoHooks -NoFirewall -NoAutostart -NoStart -NoRegister -NoBrowser   跳过对应步骤（测试用）
param([string]$Dest = (Join-Path $env:LOCALAPPDATA 'NOTE4Mobile'), [string]$Data = '', [int]$Port = 8781,
      [string]$ImportWork = '', [switch]$KeepFastStartup,
      [switch]$NoHooks, [switch]$NoFirewall, [switch]$NoAutostart, [switch]$NoStart, [switch]$NoRegister,
      [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
# Python 用 UTF-8 输出（-X utf8），这里也按 UTF-8 读，提示里的中文不乱码
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$ProgressPreference = 'SilentlyContinue'
$AppName = 'NOTE4 移动工作助手'
$Host.UI.RawUI.WindowTitle = "$AppName 安装"
Add-Type -AssemblyName System.IO.Compression.FileSystem

$here = $PSScriptRoot
$payload = Join-Path $here 'payload.zip'
$server = Join-Path $Dest 'server'
$py = Join-Path $Dest 'python\python.exe'
$pyw = Join-Path $Dest 'python\pythonw.exe'
$conf = Join-Path $Dest 'install.json'
$regKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\NOTE4Mobile'
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host "`n安装失败：$text" -ForegroundColor Red; exit 1 }

function Default-DataDir {
    # 非系统盘上的 NTFS 固定分区优先（Ubuntu 挂载它不碰 Windows 系统分区），没有就放 C 盘根目录
    $sys = $env:SystemDrive.TrimEnd(':')
    $vol = Get-Volume -ErrorAction SilentlyContinue |
        Where-Object { $_.DriveLetter -and $_.DriveType -eq 'Fixed' -and $_.FileSystem -eq 'NTFS' -and "$($_.DriveLetter)" -ne $sys } |
        Sort-Object DriveLetter | Select-Object -First 1
    if ($vol) { return "$($vol.DriveLetter):\NOTE4Mobile" }
    return "$($env:SystemDrive)\NOTE4Mobile"
}

Write-Host "$AppName：监控这台电脑上的 Codex，加上工作计划、提醒和备忘录。Windows 和 Ubuntu 共用一份数据。" -ForegroundColor Green
Write-Host "程序装到 $Dest"
if (-not (Test-Path $payload)) { Fail "找不到 payload.zip" }

# ---------------------------------------------------------------- 数据文件夹
Step "数据文件夹（Windows 和 Ubuntu 共用）"
if (Test-Path -LiteralPath $conf) {
    try { $saved = Get-Content -LiteralPath $conf -Raw -Encoding UTF8 | ConvertFrom-Json }
    catch { Fail "读不到原安装配置 $conf，请先核对数据目录" }
    if (-not $PSBoundParameters.ContainsKey('Port') -and $saved.port) { $Port = [int]$saved.port }
    if (-not $Data) {
        $Data = $saved.data
        if (-not $Data -or -not (Test-Path -LiteralPath (Join-Path $Data '.note4-data') -PathType Leaf)) {
            Fail "原移动数据目录未就绪，请检查共享盘。不会创建空数据库。"
        }
        Write-Host "沿用上次的：$Data"
    }
}
if (-not $Data) {
    $default = Default-DataDir
    Write-Host "待办、计划、备忘、设置和 key 都放在这里。Ubuntu 那边装的时候选同一个文件夹（挂载这个分区后的路径）。"
    $answer = Read-Host "数据文件夹 [直接回车 = $default]"
    $Data = if ($answer.Trim()) { $answer.Trim().Trim('"') } else { $default }
}
$Data = [IO.Path]::GetFullPath($Data)
if ($Data.TrimEnd('\') -eq ([IO.Path]::GetPathRoot($Data)).TrimEnd('\')) { $Data = Join-Path $Data 'NOTE4Mobile' }  # 选了整个盘：放到下面的文件夹里
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if ((Test-Path $Data) -and -not (Test-Path (Join-Path $Data '.note4-data'))) {
    # 别的账户可以在盘符根目录下先建好这个文件夹（文件夹的所有者能改权限），然后读到我们的 key
    $owner = (Get-Acl $Data).Owner
    if ($owner -ne $me.Name -and $owner -notmatch '\\Administrators$') { Fail "$Data 是别的账户（$owner）建的：换一个文件夹" }
}
$drive = [IO.Path]::GetPathRoot($Data)
$fs = (Get-Volume -FilePath $drive -ErrorAction SilentlyContinue).FileSystem
if ($fs -and $fs -ne 'NTFS') { Write-Warning "$drive 是 $fs，不是 NTFS：Ubuntu 可能读写不了，双系统共用数据要放在 NTFS 分区上。" }

$legacy = Join-Path $env:LOCALAPPDATA 'NOTE4Work\server\data\fridge.db'
$mobileDb = Join-Path $Data 'note4.db'
if ((Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'NOTE4Work\server\run_server.py'))) {
    Write-Warning '检测到旧工作版。请先卸载旧工作版并保留数据，避免两个后端同时运行。'
}
if (-not $ImportWork -and (Test-Path -LiteralPath $legacy -PathType Leaf) -and
    -not (Test-Path -LiteralPath $mobileDb)) {
    $answer = Read-Host '从旧工作版复制计划、待办和备忘吗？保留原库，不复制密钥和配对信息 [y/N]'
    if ($answer -match '^(y|yes|是)$') { $ImportWork = $legacy }
}
if ($ImportWork) {
    if (Test-Path -LiteralPath $mobileDb) { Fail '移动数据库已存在，不能覆盖' }
    if (-not (Test-Path -LiteralPath $ImportWork -PathType Leaf)) { Fail '找不到旧工作版数据库' }
}

# ---------------------------------------------------------------- 程序
Step "停掉正在运行的旧版本（如果有）"
$old = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Dest) -and $_.CommandLine.Contains('run_server.py') }
foreach ($p in $old) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host "已停止 PID $($p.ProcessId)" }
if ($old) { Start-Sleep -Seconds 1 }

Step "解压程序（含 Python 3.12 和全部依赖）"
$tmp = Join-Path $env:TEMP ("note4mobile-" + [guid]::NewGuid().ToString('N'))
try {
    [System.IO.Compression.ZipFile]::ExtractToDirectory($payload, $tmp)
    New-Item -ItemType Directory -Force $Dest | Out-Null
    robocopy (Join-Path $tmp 'python') (Join-Path $Dest 'python') /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { Fail "复制 Python 失败（robocopy $LASTEXITCODE）" }
    robocopy (Join-Path $tmp 'server') $server /MIR /XD data /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { Fail "复制程序失败（robocopy $LASTEXITCODE）" }
    Copy-Item (Join-Path $tmp 'uninstall.ps1') $Dest -Force
    Copy-Item (Join-Path $tmp 'version.txt') $Dest -Force
    $global:LASTEXITCODE = 0
} finally {
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
$version = (Get-Content (Join-Path $Dest 'version.txt') -Raw).Trim()
# -s -E：不读用户目录里的 site-packages、不看 PYTHON* 环境变量（万一有人“以管理员身份运行”安装程序，
# 别人放在那里的 .pth 不会跟着以管理员身份执行）
& $py -s -E -X utf8 -c "import fastapi, uvicorn, PIL, numpy, serial, zeroconf; print('Python OK')"
if ($LASTEXITCODE -ne 0) { Fail "自带的 Python 跑不起来" }

$init = & $py -s -E -X utf8 (Join-Path $server 'run_server.py') --init-data $Data
if ($LASTEXITCODE -ne 0) { Fail "数据文件夹用不了：$init" }
# 数据文件夹里有 API key 和配对密钥：只给自己和 SYSTEM（默认继承盘符根目录的权限，别的账户也能改）
icacls $Data /inheritance:r /grant:r "*$($me.User.Value):(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Warning "没能把数据文件夹设成只有你能访问（icacls $LASTEXITCODE）" }
$global:LASTEXITCODE = 0
Write-Host "数据文件夹：$Data（只有你的账户能访问）"
if ($ImportWork) {
    & $py -s -E -X utf8 (Join-Path $server 'run_server.py') --import-work $ImportWork --data $Data
    if ($LASTEXITCODE -ne 0) { Fail '旧工作版导入失败，原数据库保留。' }
}
@{ data = $Data; port = $Port; version = $version } | ConvertTo-Json | Set-Content -Path $conf -Encoding UTF8

if (-not $NoHooks) {
    Step "Codex 状态钩子（~\.codex\hooks.json，只加我们那几条，原文件先备份）"
    Push-Location $server
    try { & $py -s -E -X utf8 -m app.hooks_setup install --port $Port } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { Fail "写钩子失败" }
}

# ---------------------------------------------------------------- 要管理员权限的两件事：防火墙、快速启动
$admin = @()
# 只在“专用 / 域”网络上放行：咖啡馆、酒店这种“公用网络”上不开端口。公司 Wi-Fi 要在 Windows 里设成“专用网络”
# （设置 > 网络和 Internet > 这个 Wi-Fi 的属性），设备才连得上。老版本建的规则是 Profile Any：改过来
$fwProfiles = 'Private,Domain'
if (-not $NoFirewall) {
    foreach ($rule in @(@{ Name = "NOTE4 Mobile $Port"; Proto = 'TCP'; LocalPort = $Port },
                        @{ Name = 'NOTE4 Mobile mDNS'; Proto = 'UDP'; LocalPort = 5353 })) {
        $existing = Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue
        if (-not $existing) {
            $admin += "New-NetFirewallRule -DisplayName '$($rule.Name)' -Direction Inbound -Protocol $($rule.Proto) -LocalPort $($rule.LocalPort) -Action Allow -Profile $fwProfiles -RemoteAddress LocalSubnet | Out-Null"
        } elseif ("$($existing.Profile)" -notmatch '^(Private, Domain|Domain, Private)$') {
            $admin += "Set-NetFirewallRule -DisplayName '$($rule.Name)' -Profile $fwProfiles"
        }
    }
}
$powerKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power'
$fastStartup = (Get-ItemProperty $powerKey -Name HiberbootEnabled -ErrorAction SilentlyContinue).HiberbootEnabled
if (-not $KeepFastStartup -and $fastStartup -ne 0) {
    $admin += "Set-ItemProperty '$powerKey' -Name HiberbootEnabled -Value 0 -Type DWord"
}
if ($admin.Count -gt 0) {
    Step "管理员权限：放行防火墙端口 $Port（只放行同一局域网）、关掉快速启动（Ubuntu 才能写共用的分区）"
    $cmd = $admin -join '; '
    try {
        if ($isAdmin) { Invoke-Expression $cmd }
        else {
            Write-Host "会弹出一个管理员确认，点「是」。"
            Start-Process "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Verb RunAs -Wait -ArgumentList '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $cmd
        }
    } catch {
        Write-Warning "没有拿到管理员权限（取消了确认？）。可以再运行一次安装程序。"
    }
    if (-not $NoFirewall) {
        if (Get-NetFirewallRule -DisplayName "NOTE4 Mobile $Port" -ErrorAction SilentlyContinue) {
            Write-Host "防火墙：已放行（只在专用 / 域网络上）。公司 Wi-Fi 要在 Windows 里设成「专用网络」，设备才连得上。"
        }
        else { Write-Warning "防火墙没放行：设备会连不上这台电脑。" }
    }
    if (-not $KeepFastStartup) {
        $now = (Get-ItemProperty $powerKey -Name HiberbootEnabled -ErrorAction SilentlyContinue).HiberbootEnabled
        if ($now -eq 0) { Write-Host "快速启动：已关掉" }
        else { Write-Warning "快速启动没关掉：Windows 关机后 Ubuntu 只能只读挂载数据所在的分区，Ubuntu 那边的后端会起不来。" }
    }
}
Write-Host "注意：别让 Windows「休眠」，要切到 Ubuntu 时用「关机」或「重启」，不然 Ubuntu 也只能只读挂载。" -ForegroundColor Yellow

# ---------------------------------------------------------------- 自启动、快捷方式
$shell = New-Object -ComObject WScript.Shell
$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) "$AppName.lnk"
$runArgs = "`"$server\run_server.py`" --port $Port --data `"$Data`""
if (-not $NoAutostart) {
    Step "登录后自动在后台运行"
    $s = $shell.CreateShortcut($lnk)
    $s.TargetPath = $pyw
    $s.Arguments = $runArgs
    $s.WorkingDirectory = $server
    $s.IconLocation = "$server\assets\note4.ico"
    $s.Description = "$AppName 后端"
    $s.Save()
    Write-Host $lnk
}

if (-not $NoRegister) {
    Step "开始菜单、桌面快捷方式和「应用」里的卸载项"
    $menu = Join-Path ([Environment]::GetFolderPath('Programs')) $AppName
    New-Item -ItemType Directory -Force $menu | Out-Null
    $web = "[InternetShortcut]`r`nURL=http://127.0.0.1:$Port/`r`nIconFile=$server\assets\note4.ico`r`nIconIndex=0`r`n"
    Set-Content -Path (Join-Path $menu "$AppName.url") -Value $web -Encoding Unicode
    Set-Content -Path (Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.url") -Value $web -Encoding Unicode
    $pair = "[InternetShortcut]`r`nURL=http://127.0.0.1:$Port/pair`r`nIconFile=$server\assets\note4.ico`r`nIconIndex=0`r`n"
    Set-Content -Path (Join-Path $menu '配对设备.url') -Value $pair -Encoding Unicode
    $u = $shell.CreateShortcut((Join-Path $menu "卸载 $AppName.lnk"))
    $u.TargetPath = 'powershell.exe'
    $u.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$Dest\uninstall.ps1`""
    $u.IconLocation = "$server\assets\note4.ico"
    $u.Save()
    New-Item -Path $regKey -Force | Out-Null
    $size = [int]((Get-ChildItem $Dest -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1KB)
    $props = @{
        DisplayName = $AppName; DisplayVersion = $version; Publisher = 'NOTE4'; InstallLocation = $Dest
        DisplayIcon = "$server\assets\note4.ico"; NoModify = 1; NoRepair = 1; EstimatedSize = $size
        UninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$Dest\uninstall.ps1`""
        InstallDate = (Get-Date -Format 'yyyyMMdd'); Port = $Port; DataDir = $Data
    }
    foreach ($k in $props.Keys) {
        $type = if ($props[$k] -is [int]) { 'DWord' } else { 'String' }
        New-ItemProperty -Path $regKey -Name $k -Value $props[$k] -PropertyType $type -Force | Out-Null
    }
    Write-Host "已登记（设置 > 应用 里能卸载）"
}

if (-not $NoStart) {
    Step "启动"
    if ($isAdmin -and -not $NoAutostart) {
        Start-Process explorer.exe -ArgumentList "`"$lnk`""   # 用资源管理器打开快捷方式：后端不以管理员身份运行
    } else {
        Start-Process -FilePath $pyw -ArgumentList $runArgs -WorkingDirectory $server
    }
    $ok = $false
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 500
        try { Invoke-RestMethod "http://127.0.0.1:$Port/healthz" -TimeoutSec 2 | Out-Null; $ok = $true; break } catch {}
    }
    if (-not $ok) { Fail "后端没起来，看日志：$Dest\logs\server.log" }
    Write-Host "后端在运行：http://127.0.0.1:$Port" -ForegroundColor Green
    Write-Host ""
    Write-Host "请先在 Codex CLI 输入 /hooks，核对并信任标有 note4-mobile 的 8 条钩子，重新打开会话。" -ForegroundColor Yellow
    Write-Host "接下来："
    Write-Host "  1. 网页「设置」里填 DeepSeek API key（语音与指令共用，Ubuntu 那边共用，不用再填）。"
    Write-Host "  2. 用 USB 线把设备插到这台电脑上，在「配对设备」页点「配对」。Ubuntu 那边不用再配。"
    Write-Host "  3. Ubuntu：git clone 仓库后 ./install.sh，数据文件夹选这一个（$Data 所在分区挂载后的路径）。"
    if (-not $NoBrowser) { Start-Process "http://127.0.0.1:$Port/pair" }
}
Write-Host "`n安装完成（版本 $version）。" -ForegroundColor Green
