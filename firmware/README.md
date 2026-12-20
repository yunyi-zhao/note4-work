# NOTE4 移动工作助手固件

ZECTRIX NOTE4（黑白墨水屏版）的固件，从墨水屏助手的通用固件复制过来（2026-12-14），之后独立维护。
设备是“瘦终端”：页面由笔记本上的后端（本仓库 `server/`）渲染成 400×300 黑白图下发；
设备负责显示、按键、录音、本地走时和按时提醒。**喇叭关着**（`main/fridge_config.h` 的 `FRIDGE_SPEAKER 0`，办公室用）：
语音只用于输入，提醒到点只亮屏、闪指示灯。固件里不写入 Wi-Fi、后端地址或令牌，用 USB 在网页上配对。

## 操作

| 操作 | 作用 |
|---|---|
| 按住圆键，松开发送 | 在线语音指令，回复显示在屏幕上 |
| 单击圆键 | 回首页 |
| ▲ / ▼ | 翻看首页、Claude Code、工作计划、待办和备忘 |
| 提醒到点 | 圆键完成，▼ 稍后，▲ 关闭。默认每 5 分钟再提醒，共 3 次 |
| 长按 ▼ 3 秒 | 关机，插着 USB 时改为深睡 |
| 长按 ▲ 3 秒 | 开热点配网，再长按 3 秒取消 |

使用电池时无操作 60 秒后深睡，按下一次走时、提醒、同步或零点的最早时间醒来。时钟局刷不联网。
插 USB 时保持唤醒，每 5 分钟同步一次。后端提供 Claude Code 状态页的局刷动画。

## 编译和烧录

工程必须在英文路径下编译（本仓库在 `C:\dev\note4\note4-mobile`）。在 PowerShell 里：

```powershell
.\tools\build_firmware.ps1                 # → firmware\build-generic\note4_fridge.bin，版本号 = 编译时间
server\.venv\Scripts\python tools\release.py bundle   # 放进 server\bundled_firmware，后端启动时自动推给设备
```

`build_firmware.ps1` 去掉 Git Bash 的 MSYSTEM 等变量、加载 ESP-IDF 环境（默认用墨水屏项目的 `tools\idf-env.ps1`，
环境变量 `NOTE4_IDF_ENV` 可以换），写 `version.txt` 再编译。**只编译，不刷机。** 刷机（`flash` / `erase-flash` /
`write_flash`）和无线推送都要先征得设备主人同意。用 USB 刷（设备插在 COM4 时）：

```powershell
idf.py -B build-generic -DNOTE4_GENERIC=1 -p COM4 flash
```

设备深睡时 USB 串口会消失（没配对、用电池时 60 秒后深睡，插 USB 也不会醒），先按一下圆键叫醒它。
只有已登记的移动固件可无线更新，配对后后端把 `server\bundled_firmware` 里更新的固件自动推过去。

### 版本号和无线更新

- 版本号 = 工程根目录 `version.txt` 里的时间戳（如 `20261129.193015`），ESP-IDF 编进 `esp_app_desc`，
  设备每个请求都用 `X-Fw` 头报给后端。控制台每次编译前自动写它；手动 `idf.py build` 前想让它算新版本，
  就自己改一下这个文件（`version.txt` 不进 git）。
- 无线更新：设备同步时 `/config` 里有 `ota`（版本、大小、SHA-256、地址）且**比自己新**（不降级），
  就在闲着时（不插 USB 要电量 ≥ 30%）下载到 PSRAM，核对工程名、版本和 SHA-256，写进另一个程序槽（`main/ota.cc`），重启。
- **签名**：`sdkconfig.defaults` 开了“只认签过名的应用”（`CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT`，RSA-3072，
  不开 Secure Boot、不烧 eFuse）。写完新固件时 `esp_ota_end` 用**正在跑的固件里的公钥**验新固件的签名，
  对不上就不装——同一个 Wi-Fi 里冒充后端的人推不了自己的固件。编译时用 `firmware/ota_signing_key.pem` 自动签名
  （私钥不进仓库，`build_firmware.ps1` 没有私钥会停下、编完会验签名）。
  - 第一个签名版本要用 USB 刷进去（之前没签名的固件里没有公钥，验不了，但也不拒收签了名的固件）。
  - 私钥丢了 = 设备再也收不了无线更新，只能 USB 刷一个用新私钥签的固件。备份好。
  - fork 这个仓库自己编译的话，自己生成一把：
    `python -m espsecure generate_signing_key --version 2 --scheme rsa3072 firmware\ota_signing_key.pem`
- 退回：开了 `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE`。新固件第一次启动处于待确认，`/config` 成功后才确认；
  待确认期间不深睡，开机 5 分钟内没连上后端就主动退回旧版本（深睡醒来引导程序为了快不检查这个，只能由程序自己退）；
  启动就崩溃时由引导程序退回。同一版本最多试 3 次，记在 NVS（命名空间 `ota`）。
- 重启前后 RTC 内存不保证保留，所以有没送出的提醒确认时先不更新。

### 和电脑配对（通用固件）

- 通用固件里 Wi-Fi、服务器地址、令牌全是空的（默认端口 8781），开机就停在 “PAIR WITH A COMPUTER” 页（用电池时 60 秒后深睡，只能按键叫醒）。
- 配对信息在 NVS 命名空间 `pair`（`token` `host` `mdns` `name` `port`，`main/pair.cc`）；有它就用它，没有才用编译进来的，
  所以家里那份固件行为不变。设备醒着时（交互模式、配网模式、没配对的提示页）听 USB 串口：装 USB-Serial-JTAG 驱动、
  日志也改走驱动（没插电脑时写不出去就丢，不会卡住），一行一条命令：
  `NOTE4 HELLO` → `NOTE4 INFO {"id","fw","paired","name","host","wifi":[…]}`；
  `NOTE4 PAIR {"token","host","port","mdns","name","wifi":[{"ssid","pass"}]}` → 存好回 `NOTE4 PAIRED` 后重启；
  `NOTE4 UNPAIR` → 清掉配对（Wi-Fi 留着）回 `NOTE4 UNPAIRED` 后重启；出错回 `NOTE4 ERROR <原因>`。
  后端那边是 `app/pairing.py`（网页“配对设备”）。打开串口时先拉低 RTS 再拉低 DTR，不会把芯片复位。
- 后端回 401（令牌不对：换了电脑或后端重装过）时屏上提示 “KEY REJECTED”，插上 USB 重新配对。

### 配网

- Wi-Fi 账号按顺序试：存在 NVS 里的（命名空间 `wifi`，最多 4 个：`ssid` / `pass`、`ssid1` / `pass1` …，最近配的在前；
  手机配网和 USB 配对都往这里加，同名的替换）→ 编译进来的主 Wi-Fi → 备用 Wi-Fi
  （`FRIDGE_WIFI_EXTRA_SSIDS`，和主 Wi-Fi 同一个密码）。没连上、或者连着连着断了（路由器关了、走远了），
  同一个网络重试 2 次就换下一个，转圈试；附近根本没有的网络（扫不到、只有 5 GHz）不重试，直接换。
  一圈都连不上就提示连不上，过 30 秒再从头来一圈，一直重试。只有一个账号时和以前一样重试 8 次。
  连上的那个连同信道 / BSSID 记进 RTC 内存，下次醒来先用它（快速重连只对记下的那个网络名有效）。
  一个账号都没有时开机直接进配网。
- 开机（不是深睡醒来）连不上 Wi-Fi 时屏上提示“Hold UP 3s for Wi-Fi setup”，不会自己开热点（费电）；
  醒着时没网，状态条也会这样提示。▲ 不能唤醒深睡，先按圆键或 ▼ 叫醒再长按 ▲。
- 配网模式（`main/provision.cc`）：Wi-Fi 切到 AP+STA，热点名 `NOTE4-` + 设备 id 后 6 位大写（如 `NOTE4-ABC123`），
  WPA2，密码是每次开机随机生成的 10 个字符，只显示在屏上（以前由令牌推算，没配对的设备都一样，已改掉），最多连 2 台；
  设备地址 192.168.4.1。小程序从后端拿到同样的热点名和密码，自己连上去。进入时先扫一次附近的网络。
- 设备上的 HTTP 接口（端口 80，JSON，除了 WPA2 密码不另外验证）：

  | 接口 | 内容 |
  |---|---|
  | `GET /api/info` | `{"device_id","fw","ssid","state"}`：ssid 是进配网时设备记着的网络 |
  | `GET /api/scan` | `{"networks":[{"ssid","rssi","secure","channel"}]}`，信号强的在前，按名字去重，最多 20 个；`?refresh=1` 重新扫（2–3 秒） |
  | `POST /api/wifi` | `{"ssid","password"}`（网络名 1–32 字节，密码留空或 8–63 位）→ 202 `{"ok":true,"state":"connecting"}`，参数不对 400 `{"ok":false,"error"}`；后台去连，不等结果 |
  | `GET /api/status` | `{"state":"idle/connecting/connected/failed","ssid","ip","reason"}`，reason：`wrong_password` / `not_found` / `timeout` / `other` |
  | `GET /` | 给没有小程序的人用的网页（选网络、填密码、看结果） |

- 连上：存进 NVS，屏上显示 “WI-FI SAVED”，热点再开 15 秒（让手机读到结果）后重启。设备连上路由器时热点会跟着换到
  路由器的信道，手机可能先掉线——这时小程序改看后端：设备重启后用新网络报到（`X-Ssid` 头）就算成功。
  连不上：状态变 `failed`，屏上显示原因，热点继续开着，可以重填。
  刚无线更新、还没被后端确认的新固件配网成功时先确认它（`ota::MarkValid()`），不然重启会被引导程序退回旧版本。
- 退出：配网时再长按 ▲ 3 秒，或 10 分钟（从进入或最近一次提交算）没配好，就重启回原来的网络；一个账号都没有时改为深睡。
  配网期间不睡、不同步、不响铃。
- 每个请求带 `X-Ssid`（连着的 Wi-Fi 名，百分号编码的 UTF-8），后端据此显示设备在哪个网络上。

## 电脑不在线时

设备照常走时、显示缓存页面、亮屏提醒。电脑恢复在线后才能使用语音。移动后端的 /config 固定下发
"offline": null，设备会清除以前保存的离线包和 key，继续保留显示中文提醒所需的字库。

storage 分区布局（`main/store.h`）：0x000000 blobstore（时钟字模、状态条）、0x020000 离线包 A / B（各 128 KB）、
0x060000 离线 outbox A / B（各 64 KB）、0x080000 页面缓存（24 × 16 KB）、0x100000 中文字库（1.25 MB）。

## 结构

| 文件 | 内容 |
|---|---|
| `main/fridge_app.cc` | 唤醒、走时、同步、交互、翻页、录音、亮屏提醒和睡眠调度 |
| `main/timekeeper.cc` | 时区（POSIX 串）、校时、PCF8563 读写、时钟字模拼字 |
| `main/blobstore.cc` | storage 分区固定槽位：时钟字模包、状态条位图 |
| `main/display.cc` | 记住屏上画面，按变化矩形局刷，每 8 次局刷补一次全刷 |
| `main/voice.cc` | ES8311 录音（16 kHz，存 PSRAM，最长 30 秒），扬声器关闭 |
| `main/net.cc` | Wi-Fi（配网存的账号优先，再试编译进来的）、mDNS 查找配对时记录的地址、HTTP（设备令牌和电量、信号、`X-Ssid` 等状态头） |
| `main/provision.cc` | 配网：热点、设备上的网页和 JSON 接口、试连并保存账号 |
| `main/offline.cc` `main/cloud.cc` | 保留旧协议兼容代码，移动后端禁用离线直连 |
| `main/cjk.cc` `main/store.cc` | 设备自己画中文（字库）；storage 分区里离线包、outbox、页面缓存、字库的存放 |
| `main/ota.cc` | 无线更新：下载、校验、写另一个程序槽；新固件的确认和退回 |
| `main/keys.cc` | 10 ms 轮询三个按键，圆键给出按下 / 松开（按住说话），▼ / ▲ 按住 3 秒（关机 / 配网） |
| `components/zectrix_epd` | 官方 SSD2683 驱动，新增 `zectrix_epd_set_base_1bpp()`（深睡后不用全刷就能局刷） |
| `components/zectrix_board` | 官方板级组件：`InitMinimal()`（只走时的短唤醒用）/ `InitPeripherals()`（I2C、RTC、NFC） |

分区：nvs / otadata / phy / ota_0（4 MB，0x20000）/ ota_1（4 MB）/ storage（约 7.9 MB，布局见上面“电脑不在线时”）。

## 后端接口

见 `server/app/device_api.py` 开头的说明。
