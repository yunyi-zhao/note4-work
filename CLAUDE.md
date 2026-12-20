# NOTE4 移动工作助手（开发说明）

工作版和移动版共用一个项目，公开仓库 yunyi-zhao/note4-mobile 和 yunyi-zhao/note4-work 同步发布同一份代码和安装包。
保留移动版的双系统共享数据、静音、工作计划、提醒、备忘和 Claude Code 状态。语音只作输入，指令只用 DeepSeek Flash 1214。
家用后端和家用设备独立运行。不要导入家用库，也不要在开发机安装程序、修改家用钩子或推送固件。

## 结构

| 位置 | 内容 |
|---|---|
| `server/` | 后端（FastAPI + SQLite），`run_server.py` 是入口。`app/product.py` 是名字、端口（8781）、数据文件夹约定 |
| `firmware/` | 设备固件（ESP-IDF v5.5.6），只编译通用固件。见 `firmware/README.md` |
| `installer/exe/` | Windows 安装程序里的 `setup.ps1` / `uninstall.ps1`（IExpress 自解压 exe） |
| `install.sh` `uninstall.sh` | Ubuntu 安装 / 卸载（`git clone` 后运行） |
| `tools/` | `build_firmware.ps1`（编译固件）、`release.py`（放固件进安装包、泄露检查、推送和发 Release）、`build_exe.py`、`package.py` |

## 双系统怎么做的

- 数据文件夹两个系统共用（一般在 Windows 的 NTFS 分区上）：`run_server.py --data <文件夹>`，数据库是里面的 `note4.db`。
  文件夹里必须有标记文件 `.note4-data`（安装脚本用 `run_server.py --init-data` 放），没有就等最多 2 分钟再退出（代码 2），
  绝不在没挂上的空挂载点上建库；写不进去（Windows 快速启动 / 休眠导致只读挂载）也退出。日志在安装目录的 `logs/`。
- 配对密钥（`device_token`）和 mDNS 名（`note4m-xxxxxx`，第一次用时随机起，`netinfo.mdns_host`）都在共用的数据库里，
  所以设备配对一次，两个系统都认。
- 地址类设置按系统分开存：`db.get_os_setting` / `set_os_setting`（`public_host@nt` / `@posix`）。
- 后端启动时删掉这次开机以前的 Claude Code 会话（`claude_watch.forget_before_boot`）：换系统后不显示另一个系统的会话。
- 设备用的中文字库（`fontpack.py`，电脑不在线时设备画提醒页、看缓存页面用）文件名不看字体文件（`_font_key`），
  两个系统共用一份，换系统时设备不重新下载。
- 时区默认跟随电脑（`clock.system_tz`：Windows 读注册表映射成 IANA 名，Ubuntu 读 /etc/timezone）。
- 设备完全不出声（办公室用，2026-12-14 用户要求）：固件 `fridge_config.h` 的 `FRIDGE_SPEAKER 0` 让 `Voice::Beep` /
  `PlayAsync` 什么都不做——提醒到点只亮屏、闪指示灯，按住圆键说话时没有“嘀”（指示灯亮着就是在听）。后端也不给任何音频：
  `/config` 的 `"offline"` 恒为 null（设备会删掉以前存的离线包和 key），语音回复和 Claude Code 提醒都是 `"audio": null`，
  提醒没有语音。屏幕和网页上的文字说“提醒”不说“响铃”。固件里朗读 / 离线的代码还在，只是用不到。
- Windows 安装时关快速启动（HKLM `HiberbootEnabled=0`，和防火墙一起要一次管理员确认）；Ubuntu `install.sh` 把 NTFS 分区写进
  `/etc/fstab`（先问、先备份；测试时用 `NOTE4_FSTAB` / `NOTE4_MNT_ROOT` 换成临时位置）。

## 规矩

- 测试只用 mock：`server\.venv\Scripts\python -m pytest`（在 `server/` 里运行）。没有用户同意不调用真实的 Claude / DeepSeek API。
- 刷机（`flash` / `erase-flash` / `write_flash`）和无线推送固件之前必须先征得用户同意。注意：后端启动时会把
  `server/bundled_firmware` 里更新的固件自动推给**配对着它的**设备，所以在开发电脑上用真设备配对测试前也要先问。
- `idf.py` 只在 PowerShell 里跑（用 `tools\build_firmware.ps1`，它会去掉 Git Bash 的 MSYSTEM 等变量）。
- 不要在开发电脑上真装（会换掉这台电脑的 Claude Code 钩子、改快速启动）。测 Windows 安装程序：exe `/T:<目录> /C` 解压，
  设 `CLAUDE_CONFIG_DIR=<临时目录>`，`setup.ps1 -Dest <临时> -Data <临时> -Port 8792 -KeepFastStartup -NoFirewall
  -NoAutostart -NoRegister -NoBrowser`，再 `uninstall.ps1 -RemoveData -Quiet`。测 Ubuntu：在 WSL 里假 HOME + 假的
  lsblk / findmnt / sudo / systemctl（2026-12-14 这样测过一整圈）。
- 两个公开仓库的 main 保留各自历史，发布时 Git 树、版本标签和安装包 SHA-256 必须一致。只构建一次安装包。
  维护者从移动版工作树开发，使用项目的 publish_github.py 同步工作版镜像。推送前运行 tools/release.py check。
  提交使用 GitHub noreply 邮箱，不添加会话或共同作者记录。推送和发布需要用户明确授权。
- 每次新增签名移动固件时把版本登记到 server/app/ota.py 的 MOBILE_FIRMWARE。不能向旧工作固件推送。
- 仓库里不能出现开发电脑的用户目录、key、令牌、家里的 Wi-Fi、私钥（`release.py check` 会查）。

## 安全（2026-12-15 仓库公开后做的一轮，别改回去）

- **固件签名**：`sdkconfig.defaults` 开了 `CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT`（RSA，不开 Secure Boot、不烧 eFuse）。
  新固件必须用和设备上正在跑的那个**同一把私钥**签名，`esp_ota_end` 才收。私钥是 `firmware/ota_signing_key.pem`
  （`.gitignore` 的 `*.pem`，泄露检查也查 `PRIVATE KEY`），备份在 `C:\dev\note4\keys\`。**丢了私钥就再也推不了无线更新**，
  只能插 USB 刷。`tools/build_firmware.ps1` 没有私钥会停下，编完验签名；`release.py bundle` 拒收没签名的固件。
  设备只升不降（`ota::IsNewer`）。
- **固件里后端给的数据都当不可信**：区域坐标过 `Display::RectOk`；`patch_rect` 的缓冲按整屏分配；动画帧长度变了重新下；
  时钟字模包检查在屏幕内；字库包的长度检查不能溢出；请求路径必须以 `/` 开头、没有控制字符；离线包一律不装（会删掉旧的）；
  配网热点密码每次开机随机生成。
- **后端**（`app/security.py`）：Host 白名单（IP、localhost、本机 mDNS 名、对外地址）防 DNS 重绑定；非 GET 请求要同源
  （`Origin` / `Sec-Fetch-Site`），不带这两个头的（curl 钩子）放行；带 `Forwarded` / `X-Forwarded-*` / `Via` 的不算本机，
  uvicorn `proxy_headers=False`。手机用的 `web_token` 和设备的 `device_token` 分开，设置页可以换 `web_token`，
  网页上不显示设备令牌，日志里的 `?t=` 打码。模板里不要把数据拼进 `onclick` 之类的内联脚本（用 `data-*`）。
  设备 id 只收 `[A-Za-z0-9_-]{1,32}`。请求体用 `security.read_capped` 限大小。测试在 `tests/test_security.py`。
- **安装**：防火墙规则只在 Private / Domain 网络；Windows 数据文件夹 `icacls` 只给当前用户和 SYSTEM，不用别的账户建的文件夹；
  Ubuntu 挂载 `umask=077`。数据文件夹不能是整个盘 / 挂载点 / 用户目录 / 有别的文件的文件夹（`run_server.unsafe_data_dir`），
  卸载删数据只删我们的文件（`run_server.py --remove-data`）。依赖按 `server/requirements-lock.txt`（带 SHA-256）装，
  改了 `requirements-server.txt` 要重新生成（命令在 `tools/build_exe.py` 开头）。
- **还没做的**：设备和后端之间是明文 HTTP、设备令牌明文传（要做的话：请求用令牌做 HMAC 签名，或者给后端配自签名证书、
  配对时把证书写进设备）。设备 NVS 没加密（USB 能读出 Wi-Fi 密码）。
