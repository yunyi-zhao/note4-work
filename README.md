# NOTE4 工作助手

一台 NOTE4 黑白墨水屏放在办公桌上，显示**你电脑上 Claude Code 的工作状态**，外加工作计划、提醒事项和备忘录。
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
| 待办 | 所有提醒事项。到点响铃：圆键完成、▼ 稍后、▲ 关闭。没人按键的话每 5 分钟再响一次，最多到过点 1 小时（间隔在“设置”里改） |
| 备忘录 | 记下来的东西 |

按住圆键说话，比如：

- “今天下午两点和导师开会”“明天上午写周报”“这周五前交论文”
- “记一下，服务器密码在 1Password 的 work 库里”
- “今天还有什么安排”
- “去 xx 项目里把登录页修一下”：在这台电脑上开一个新的 Claude Code 会话，要先在设置里填项目文件夹

## 要注意

- 设备只支持 2.4 GHz Wi-Fi，不支持要输入用户名的企业 Wi-Fi（WPA2-Enterprise）。
  公司 Wi-Fi 不让设备之间互相访问（客户端隔离）时，设备连不上电脑，可以改用手机热点。
- 这台电脑要开着、后端在运行，设备才有内容。设备自己会走时、按时响铃，离线也响。
- 局域网里的手机想打开网页，用设置页里的“手机访问地址”（带令牌）。
- Ubuntu 开着 ufw 防火墙的话，要放行端口：`sudo ufw allow from 192.168.0.0/16 to any port 8780 proto tcp`（按你的局域网网段改）。
