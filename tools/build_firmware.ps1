# 编译 NOTE4 移动工作助手的通用固件 → firmware\build-generic\note4_fridge.bin
#   .\tools\build_firmware.ps1
# 只编译，不刷机、不推送。版本号 = 编译时间（写进 firmware\version.txt，ESP-IDF 编进固件，设备随 X-Fw 报给后端，
# 后端只推比设备上新的）。ESP-IDF 环境脚本默认用墨水屏项目里那个，可以用环境变量 NOTE4_IDF_ENV 换。
#
# 固件用 firmware\ota_signing_key.pem 签名（不进仓库）。设备无线更新只认用同一把私钥签过名的固件，
# 换了私钥的固件只能插 USB 刷。自己 fork 的话：python -m espsecure generate_signing_key --version 2 --scheme rsa3072 firmware\ota_signing_key.pem
$ErrorActionPreference = 'Stop'
foreach ($v in 'MSYSTEM', 'MSYSTEM_PREFIX', 'MINGW_PREFIX') { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
$idfEnv = if ($env:NOTE4_IDF_ENV) { $env:NOTE4_IDF_ENV } else { Join-Path $env:USERPROFILE 'Desktop\My Projects\墨水屏\tools\idf-env.ps1' }
. $idfEnv
$fw = Join-Path (Split-Path $PSScriptRoot -Parent) 'firmware'
$key = Join-Path $fw 'ota_signing_key.pem'
if (-not (Test-Path $key)) {
    throw "没有签名私钥 $key：从备份拷回来（设备上的固件是用它签的）。只有全新的设备才可以新生成一把（见上面的注释）"
}
$version = Get-Date -Format 'yyyyMMdd.HHmmss'
Set-Content -Path (Join-Path $fw 'version.txt') -Value $version -Encoding ascii
Push-Location $fw
try {
    idf.py -B build-generic -DNOTE4_GENERIC=1 build
    if ($LASTEXITCODE) { throw "idf.py failed ($LASTEXITCODE)" }
    # 确认签上了：没签名的固件，设备收到无线更新会拒收
    python -m espsecure verify_signature --version 2 --keyfile $key build-generic\note4_fridge.bin
    if ($LASTEXITCODE) { throw "固件签名验证失败" }
} finally { Pop-Location }
Write-Host "firmware $version (signed) -> $fw\build-generic\note4_fridge.bin"
