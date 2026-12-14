# NOTE4 工作助手

一台 NOTE4 黑白墨水屏放在办公桌上，显示**你电脑上 Claude Code 的工作状态**，外加工作计划、提醒事项和备忘录；网页上还能拍小票记冰箱库存。
后端装在要监控的那台电脑上（Windows 或 Ubuntu）。设备用 USB 线配对一次，之后走局域网连它：电脑在家就连家里的 Wi-Fi，
带去公司就连公司的 Wi-Fi。

## 安装

### Windows

下载 **[NOTE4WorkSetup.exe](https://github.com/yunyi-zhao/note4-work/releases/latest/download/NOTE4WorkSetup.exe)**
（约 38 MB，[Releases](https://github.com/yunyi-zhao/note4-work/releases) 页里也有），双击安装。

- 安装包是一个文件，自带 Python 和依赖，装的时候不用联网。
- 没有数字签名：Windows 提示“已保护你的电脑”时，点“更多信息 → 仍要运行”。
- 会弹一次管理员确认，用来加防火墙规则（端口 8780 和 mDNS，只放行同一局域网）。
- 装到 `%LOCALAPPDATA%\NOTE4Work`，登录后自动在后台运行；开始菜单和桌面上有“NOTE4 工作助手”。
- 升级：下载新的 exe 再装一次，数据保留。
- 卸载：“设置 > 应用”里找“NOTE4 工作助手”，它会问要不要连数据一起删。

### Ubuntu

```bash
sudo apt install -y git          # 没有 git 的话
git clone https://github.com/yunyi-zhao/note4-work.git
cd note4-work
./install.sh                     # 换端口：./install.sh 8790
```

- 用 [uv](https://astral.sh/uv) 建 Python 3.12 环境、装依赖，这一步要联网。
- 没有中文字体会装 `fonts-noto-cjk`，还会把你加进 `dialout` 组（USB 配对要用，**注销重新登录后生效**）。这两步会问 sudo 密码。
- 装到 `~/.local/share/note4-work`，作为 systemd 用户服务 `note4-work` 运行。看状态用 `systemctl --user status note4-work`，
  看日志用 `journalctl --user -u note4-work`。
- 升级：`git pull && ./install.sh`，数据保留。
- 卸载：`./uninstall.sh`，加 `--remove-data` 连数据一起删。

两边都会往 `~/.claude/settings.json` 加 Claude Code 状态钩子。只加我们那几条，原文件先备份成 `settings.json.note4-backup`；
卸载时也只去掉这几条。装完会打开 http://127.0.0.1:8780/pair 。

## 第一次用

1. 打开 http://127.0.0.1:8780 →“设置”：填 AI 的 key（Claude 或 DeepSeek）、DeepSeek 语音的 key 和天气地点。
   “AI 和语音”最上面的表里，每件事（语音 / 文字指令、联网查询、读小票、小票网站核对）各自选模型和思考力度：
   Claude Haiku 5.5 / Sonnet 5.5 / Opus 5.5 / Fable 5.2，语音指令还能选 DeepSeek Flash / V4 Pro。语音识别和朗读固定用 DeepSeek。
   想用语音开 Claude Code，还要填“项目文件夹”，也就是你的项目都放在哪个文件夹下。
2. 用 USB 线把设备插到这台电脑上 →“配对设备”页 → 确认 Wi-Fi 名称（默认是这台电脑现在连的）→ 点“配对”。
   密码不填，就用这台电脑存的那个 Wi-Fi 的密码。设备重启，连上后页面显示“✓ 已经连上”，就可以拔线了。
3. 换地方（比如带去公司）：再插上 USB 配一次，填公司的 Wi-Fi。设备最多记 4 个 Wi-Fi，哪个在就连哪个。
   电脑换了 IP 也没关系，设备按 `note4-<电脑名>.local` 找它。

配对写进设备的是：这台电脑的地址、端口、配对密钥和 Wi-Fi。设备以后每个请求都带着这个密钥，别的电脑上的后端不认。
Wi-Fi 密码只经过 USB 线。设备没配对时，屏幕上显示 “PAIR WITH A COMPUTER”。

设备要先刷过 NOTE4 通用固件（只刷一次）。之后的新固件跟着安装包走，后端启动后自动推给设备，设备下次同步时自己更新。

## 设备上的页面

▲▼ 翻页：

| 页面 | 内容 |
|---|---|
| 首页 | 大时钟、天气、今天的安排，以及 Claude Code 现在的状态（几个在干活、几个等你确认） |
| Claude Code | 这台电脑上各个 Claude Code 会话：在干活 / 等你确认 / 做完了，有像素小 Claude 动画。等你确认超过 20 秒、或者全部做完时“叮咚”并朗读。“做完了”只说一遍：会话自己醒过来接着干的（后台任务、/loop）做完了不再报，你再给它发消息才会再报 |
| 工作计划 | 上半屏是今天按时间排的安排（下一件反白），下半屏是接下来几天，每天一行 |
| 待办 | 所有提醒事项。到点响铃：圆键完成、▼ 稍后、▲ 关闭。没人按键的话过 5 分钟再响，一共最多响 3 次，还不确认就先不响了，待办留着（间隔和次数在“设置”里改） |
| 备忘录 | 记下来的东西 |

按住圆键说话，比如：

- “今天下午两点和导师开会”“明天上午写周报”“这周五前交论文”
- “记一下，服务器密码在 1Password 的 work 库里”
- “今天还有什么安排”
- “去 xx 项目里把登录页修一下”：在这台电脑上开一个新的 Claude Code 会话，要先在设置里填项目文件夹

## 拍小票入库（可选）

网页的“冰箱”页（手机浏览器也行）上传超市小票照片，长小票可以分几张从上往下拍。Claude（默认 Sonnet 5.5，设置里可换）读小票：
抵掉取消的、合并买了几件的，把要冷藏 / 冷冻的和常温但很快会坏的东西直接加进库存，按常见包装日期估保质期；
酒、宠物食品、常温干货不放，页面上写明原因，整张小票可以撤销。这一步要在“设置”里填 Anthropic API key。

读完以后还可以**用这台电脑的 Chrome 去超市网站核对**（Sainsbury's、Tesco、Waitrose、Asda、Morrisons、Ocado；
只在 Sainsbury's 上实测过）：后台开 Claude Code 会话，在 Chrome 里开自己的标签页，搜每样东西、读商品页的存放说明和
保质期，再改库存里的位置和到期日。只读网页（不点击、不填表、不执行脚本），只打开那家超市的网址；一张三十来样的小票
大约 8 分钟。这一步要先**在终端里**做好三件事：

1. **装 Claude Agent SDK**（下载约 100 MB，自带 Claude Code）：
   - Windows，在 PowerShell 里运行（装完会自动重启后端）：
     ```powershell
     & "$env:LOCALAPPDATA\NOTE4Work\server\install_agent_sdk.ps1"
     ```
     装在 `%LOCALAPPDATA%\NOTE4Work\addons`，以后升级工作助手不用重装。
   - Ubuntu（没实测过 Chrome 扩展）：
     ```bash
     S=~/.local/share/note4-work/server
     uv pip install --python $S/.venv/bin/python -c <(sed 's/\[[^]]*\]//' $S/requirements-server.txt) claude-agent-sdk==0.2.193
     systemctl --user restart note4-work
     ```
2. **登录 Claude**：终端里运行 `claude`，输入 `/login`，用 claude.ai 账号（Pro、Max 等订阅）登录。
   Chrome 扩展只认这种登录，用 API key 登录的 Claude Code 会把它关掉；核对网站用的是这个账号的订阅额度。
3. **Chrome 装 Claude 扩展**（Chrome 网上应用店里的 “Claude”，即 Claude in Chrome），登录同一个账号。核对时 Chrome 要开着。

没装好时冰箱页会写明缺哪一步，小票照样按小票估的入库；装好后点“用 Chrome 核对超市网站”再核对一次。
不想用的话在“设置 → 拍小票入库后”选“只看小票估”。

## 要注意

- 设备只支持 2.4 GHz Wi-Fi，不支持要输入用户名的企业 Wi-Fi（WPA2-Enterprise）。
  公司 Wi-Fi 不让设备之间互相访问（客户端隔离）时，设备连不上电脑，可以改用手机热点。
- 这台电脑关机或者后端没开时，设备自己连 DeepSeek 照常听说：能问答、加提醒 / 待办 / 备忘、开计时（到点照样响），
  翻页看的是电脑最后一次在线时的页面，页脚写着“电脑离线”。离线时说的话等电脑开了自动补上；Claude Code 状态和联网查询要电脑开着。
  为此 DeepSeek key 会存进设备（没加密），可以在“设置”里给设备单独填一个限额的 key，或者把这个功能关掉（设备只走时、响铃）。
- 局域网里的手机想打开网页，用设置页里的“手机访问地址”（带令牌）。
- Ubuntu 开着 ufw 防火墙的话，要放行端口：`sudo ufw allow from 192.168.0.0/16 to any port 8780 proto tcp`（按你的局域网网段改）。
