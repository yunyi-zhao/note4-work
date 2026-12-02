#!/usr/bin/env bash
# NOTE4 工作助手：装在要监控 Claude Code 的这台 Ubuntu 电脑上。在仓库文件夹里运行：
#   ./install.sh            # 端口 8780
#   ./install.sh 8790       # 换端口
# 升级：git pull && ./install.sh（数据保留）。
#
# 做的事：
#   1. 把 server/ 复制到 ~/.local/share/note4-work/server（data/ 和 .venv/ 不动）
#   2. 没有 uv 就装 uv（https://astral.sh/uv），用它建 Python 3.12 虚拟环境、装依赖
#   3. 没有中文字体就装 fonts-noto-cjk；把你加进 dialout 组（USB 配对要读写串口）——这两步会问 sudo 密码
#   4. 往 ~/.claude/settings.json 加 Claude Code 状态钩子（只加我们那几条，原文件先备份）
#   5. 注册成 systemd 用户服务 note4-work（登录后自动运行）并启动，打开“配对设备”页
set -euo pipefail

PORT="${1:-8780}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/server"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/note4-work"
SERVER="$DEST/server"
PY="$SERVER/.venv/bin/python"
UNIT="$HOME/.config/systemd/user/note4-work.service"

step() { printf '\n\033[36m== %s\033[0m\n' "$1"; }

[ -f "$SRC/run_server.py" ] || { echo "找不到 $SRC/run_server.py：请在仓库文件夹里运行 ./install.sh"; exit 1; }

step "停掉正在运行的旧版本（如果有）"
systemctl --user stop note4-work.service 2>/dev/null || true

step "复制程序到 $SERVER"
mkdir -p "$SERVER"
(cd "$SRC" && tar cf - --exclude=__pycache__ --exclude=./data --exclude=./.venv .) | (cd "$SERVER" && tar xf -)

step "准备 Python 环境"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
    echo "安装 uv（Python 包管理器，装在你的用户目录里）…"
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- https://astral.sh/uv/install.sh | sh
    else
        echo "需要 curl 或 wget 来下载 uv：sudo apt install -y curl"; exit 1
    fi
fi
[ -x "$PY" ] || uv venv --python 3.12 "$SERVER/.venv"
uv pip install --python "$PY" -r "$SERVER/requirements-server.txt"

step "中文字体"
if (cd "$SERVER" && "$PY" -c "import sys; from app import render; sys.exit(0 if render.font_path('regular') else 1)"); then
    echo "有了：$(cd "$SERVER" && "$PY" -c "from app import render; print(render.font_path('regular'))")"
else
    echo "没有中文字体，安装 fonts-noto-cjk（屏幕上的中文要用）"
    sudo apt-get install -y fonts-noto-cjk || echo "!! 装字体失败：设备屏幕上的中文会显示成方块，之后可以手动 sudo apt install fonts-noto-cjk"
fi

step "USB 串口权限（配对用）"
if id -nG "$USER" | grep -qw dialout; then
    echo "已经在 dialout 组里"
else
    if sudo usermod -aG dialout "$USER"; then
        echo "已把 $USER 加进 dialout 组：注销重新登录后生效（之前配对会提示没有串口权限）"
    else
        echo "!! 没加成：配对前请运行 sudo usermod -aG dialout $USER 然后重新登录"
    fi
fi

step "Claude Code 状态钩子"
(cd "$SERVER" && "$PY" -m app.hooks_setup install --port "$PORT")

step "登录后自动运行（systemd 用户服务 note4-work）"
mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<EOF
[Unit]
Description=NOTE4 work assistant backend (port $PORT)
After=network-online.target

[Service]
WorkingDirectory=$SERVER
Environment=FRIDGE_PROFILE=work
Environment=FRIDGE_PORT=$PORT
Environment=PYTHONUTF8=1
ExecStart="$PY" "$SERVER/run_server.py" --port $PORT
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now note4-work.service

step "启动"
ok=0
for _ in $(seq 1 40); do
    sleep 0.5
    if "$PY" -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:$PORT/healthz', timeout=2)" 2>/dev/null; then ok=1; break; fi
done
if [ "$ok" != 1 ]; then
    echo "后端没起来，看日志：journalctl --user -u note4-work -n 50"; exit 1
fi
printf '\033[32m后端在运行：http://127.0.0.1:%s\033[0m\n' "$PORT"
if command -v ufw >/dev/null 2>&1 && sudo -n ufw status 2>/dev/null | grep -q "Status: active"; then
    echo "ufw 防火墙开着：sudo ufw allow from 192.168.0.0/16 to any port $PORT proto tcp（按你的局域网网段改）"
fi
echo "接下来：1) 网页“设置”里填 AI 和语音的 key、天气地点、项目文件夹；2) 用 USB 线插上设备，在“配对设备”页点配对。"
command -v xdg-open >/dev/null 2>&1 && xdg-open "http://127.0.0.1:$PORT/pair" >/dev/null 2>&1 || true
