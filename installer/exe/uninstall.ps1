# NOTE4 移动工作助手：卸载（从「设置 > 应用」或开始菜单里的「卸载 NOTE4 移动工作助手」运行）。
# 停掉后端，去掉 Claude Code 钩子、自启动、快捷方式、防火墙规则和卸载登记。
# 数据在共用的数据文件夹里（Ubuntu 那边也在用），会问要不要一起删；默认留着。快速启动不会自动打开。
param([switch]$RemoveData, [switch]$KeepData, [switch]$Quiet)
$ErrorActionPreference = 'Continue'
# Python 用 UTF-8 输出（-X utf8），这里也按 UTF-8 读，提示里的中文不乱码
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$AppName = 'NOTE4 移动工作助手'
$Dest = $PSScriptRoot
$server = Join-Path $Dest 'server'
$py = Join-Path $Dest 'python\python.exe'
$Data = ''
try { $Data = (Get-Content (Join-Path $Dest 'install.json') -Raw | ConvertFrom-Json).data } catch {}
Add-Type -AssemblyName System.Windows.Forms

# 只在真的安装目录里运行：从 git 仓库、下载文件夹里直接运行这个脚本时，下面的“删掉程序目录”会删错地方
$looksInstalled = (Test-Path (Join-Path $Dest 'version.txt')) -and (Test-Path (Join-Path $Dest 'server\run_server.py')) -and
    ($Dest.TrimEnd('\') -ne ([IO.Path]::GetPathRoot($Dest)).TrimEnd('\'))
if (-not $looksInstalled) {
    Write-Warning "$Dest 不像是 $AppName 的安装目录，什么都没做"
    exit 1
}

if (-not $Quiet -and -not $RemoveData -and -not $KeepData) {
    $answer = [System.Windows.Forms.MessageBox]::Show("要卸载 $AppName 吗？", $AppName, 'YesNo', 'Question')
    if ($answer -ne 'Yes') { exit 0 }
    if ($Data) {
        # 单独问、默认按钮是「否」：以前一个对话框里「否」= 连数据删掉，容易点错
        $answer = [System.Windows.Forms.MessageBox]::Show(
            "也删掉数据吗（待办、备忘录、设置和 key）？`n$Data`nUbuntu 那边也在用这份数据。一般选「否」，留着。",
            $AppName, 'YesNo', 'Warning', 'Button2')
        $RemoveData = $answer -eq 'Yes'
    }
}

Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Dest) -and $_.CommandLine.Contains('run_server.py') } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1

$dataNote = ''
if (Test-Path $py) {
    Push-Location $server
    try { & $py -s -E -X utf8 -m app.hooks_setup uninstall } finally { Pop-Location }
    # 只删我们写的文件（数据库、固件、字库、标记文件），文件夹空了才删；没有标记文件的文件夹不碰
    if ($RemoveData -and $Data) { $dataNote = & $py -s -E -X utf8 (Join-Path $server 'run_server.py') --remove-data $Data }
}
foreach ($f in @((Join-Path ([Environment]::GetFolderPath('Startup')) "$AppName.lnk"),
                 (Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.url"),
                 (Join-Path ([Environment]::GetFolderPath('Programs')) $AppName))) {
    if (Test-Path $f) { Remove-Item $f -Recurse -Force }
}
if (Get-NetFirewallRule -DisplayName 'NOTE4 Mobile*' -ErrorAction SilentlyContinue) {
    try {
        Start-Process "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Verb RunAs -Wait -ArgumentList '-NoProfile', '-Command', "Remove-NetFirewallRule -DisplayName 'NOTE4 Mobile*'"
    } catch { Write-Warning "防火墙规则没删（取消了管理员确认）" }
}
Remove-Item 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\NOTE4Mobile' -Recurse -Force -ErrorAction SilentlyContinue

Set-Location $env:TEMP
Remove-Item $Dest -Recurse -Force -ErrorAction SilentlyContinue
$done = if ($RemoveData) { "已卸载。$dataNote" } elseif ($Data) { "已卸载。数据留在 $Data（重新安装、或者 Ubuntu 那边会接着用）" } else { '已卸载。' }
if ($Quiet) { Write-Host $done } else { [System.Windows.Forms.MessageBox]::Show($done, $AppName) | Out-Null }
