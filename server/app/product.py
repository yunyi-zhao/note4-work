"""这个项目的名字、端口和数据文件夹约定（NOTE4 移动工作助手：装在一台双系统笔记本的 Windows 和 Ubuntu 上）。"""

from __future__ import annotations

NAME = "NOTE4 移动工作助手"
SHORT_NAME = "移动工作助手"
SLUG = "note4-mobile"            # Ubuntu 安装目录和 systemd 用户服务名
WINDOWS_DIR = "NOTE4Mobile"      # Windows 安装目录（%LOCALAPPDATA% 下）
DEFAULT_PORT = 8781              # 和墨水屏助手家用版（8780）错开
MDNS_PREFIX = "note4m"           # 设备按 note4m-xxxxxx.local 找后端，名字存在共用的数据库里，两个系统一样

# 两个系统共用的数据文件夹（一般在 Windows 的 NTFS 分区上，Ubuntu 挂载它）。安装脚本建文件夹时放一个标记文件：
# 启动时看不到它（分区还没挂上、挂错了地方）就不开数据库，免得在空的挂载点上新建一个。
DATA_MARKER = ".note4-data"
DB_NAME = "note4.db"
