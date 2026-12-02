#!/usr/bin/env bash
# NOTE4 工作助手：卸载。停掉并删除 systemd 用户服务、去掉 Claude Code 钩子。
# 数据（待办、备忘、设置里的 key）在 ~/.local/share/note4-work/server/data，默认保留；
#   ./uninstall.sh                  # 删程序，留数据
#   ./uninstall.sh --remove-data    # 连数据一起删
set -euo pipefail
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/note4-work"
SERVER="$DEST/server"
UNIT="$HOME/.config/systemd/user/note4-work.service"

systemctl --user disable --now note4-work.service 2>/dev/null || true
rm -f "$UNIT"
systemctl --user daemon-reload 2>/dev/null || true
if [ -x "$SERVER/.venv/bin/python" ]; then
    (cd "$SERVER" && .venv/bin/python -m app.hooks_setup uninstall) || true
fi
if [ "${1:-}" = "--remove-data" ]; then
    rm -rf "$DEST"
    echo "已删除 $DEST（含数据）"
else
    find "$SERVER" -mindepth 1 -maxdepth 1 ! -name data -exec rm -rf {} +
    echo "程序已删除；数据留在 $SERVER/data（重新安装会接着用）"
fi
