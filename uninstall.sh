#!/usr/bin/env bash
# NOTE4 移动工作助手：从 Ubuntu 卸载。停掉并删除 systemd 用户服务、去掉 Claude Code 钩子、删掉程序。
# 数据在和 Windows 共用的数据文件夹里，默认保留（Windows 那边也在用）：
#   ./uninstall.sh                  # 删程序，留数据
#   ./uninstall.sh --remove-data    # 连数据文件夹一起删（Windows 那边的数据也就没了）
# /etc/fstab 里加的那两行不动（别的程序可能也用这个分区），不要了就自己删掉。
set -euo pipefail
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/note4-mobile"
SERVER="$DEST/server"
CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/note4-mobile"
CONF="$CONF_DIR/install.conf"
UNIT="$HOME/.config/systemd/user/note4-mobile.service"
SAVED_DATA=""
if [ -f "$CONF" ]; then
    # shellcheck disable=SC1090
    . "$CONF"
fi

systemctl --user disable --now note4-mobile.service 2>/dev/null || true
rm -f "$UNIT"
systemctl --user daemon-reload 2>/dev/null || true
NOTE=""
if [ -x "$SERVER/.venv/bin/python" ]; then
    (cd "$SERVER" && .venv/bin/python -m app.hooks_setup uninstall) || true
    # 只删我们写的文件（数据库、固件、字库、标记文件），文件夹空了才删；没有标记文件的文件夹不碰。
    # 以前是 rm -rf 整个文件夹：数据文件夹选成了整个分区的话会删光
    if [ "${1:-}" = "--remove-data" ] && [ -n "$SAVED_DATA" ]; then
        NOTE="$("$SERVER/.venv/bin/python" "$SERVER/run_server.py" --remove-data "$SAVED_DATA" || true)"
    fi
fi
rm -rf "$DEST"
if [ -n "$NOTE" ]; then
    echo "程序已删除。$NOTE"
elif [ -n "$SAVED_DATA" ]; then
    echo "程序已删除；数据留在 $SAVED_DATA（重新安装、或者 Windows 那边会接着用）"
else
    echo "程序已删除"
fi
rm -rf "$CONF_DIR"
