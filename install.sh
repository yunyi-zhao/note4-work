#!/usr/bin/env bash
# NOTE4 移动工作助手：装在双系统笔记本的 Ubuntu 上。在仓库文件夹里运行：
#   ./install.sh                                   # 会问数据文件夹（和 Windows 共用）
#   ./install.sh --data /mnt/windows/NOTE4Mobile   # 直接指定
#   ./install.sh --import-work /path/to/fridge.db   # 旧工作版首次导入，限新数据目录
# 其他参数：--port 8781   --no-fstab（不写 /etc/fstab，分区要自己挂好）   -y（都按默认，不问）
# 升级：git pull && ./install.sh（沿用上次的数据文件夹和端口，数据保留）。
#
# 做的事：
#   1. 把 server/ 复制到 ~/.local/share/note4-mobile/server，用 uv 建 Python 3.12 环境、装依赖
#   2. 数据文件夹：和 Windows 共用一个（一般在 Windows 的 NTFS 分区上）。分区还没写进 /etc/fstab 的话，
#      问过你以后写进去，开机自动挂载（后端登录后就要用）——这一步要 sudo
#   3. 没有中文字体就装 fonts-noto-cjk；把你加进 dialout 组（USB 配对要读写串口）——也要 sudo
#   4. 往 ~/.codex/hooks.json 加 Codex 状态钩子（只加我们那几条，原文件先备份）
#   5. 注册成 systemd 用户服务 note4-mobile（登录后自动运行）并启动，打开网页
set -euo pipefail

PORT=""
DATA=""
IMPORT_WORK=""
NO_FSTAB=0
YES=0
while [ $# -gt 0 ]; do
    case "$1" in
        --port) PORT="$2"; shift 2 ;;
        --import-work) IMPORT_WORK="$2"; shift 2 ;;
        --data) DATA="$2"; shift 2 ;;
        --no-fstab) NO_FSTAB=1; shift ;;
        -y|--yes) YES=1; shift ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "不认识的参数：$1（./install.sh --help）"; exit 1 ;;
    esac
done

APP="NOTE4 移动工作助手"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/server"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/note4-mobile"
SERVER="$DEST/server"
PY="$SERVER/.venv/bin/python"
CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/note4-mobile"
CONF="$CONF_DIR/install.conf"
UNIT="$HOME/.config/systemd/user/note4-mobile.service"
MARKER=".note4-data"
FOLDER="NOTE4Mobile"
FSTAB="${NOTE4_FSTAB:-/etc/fstab}"   # 测试时换成临时文件
MNT_ROOT="${NOTE4_MNT_ROOT:-/mnt}"
UV_VERSION="0.11.21"   # 没装 uv 时下载这个版本的安装脚本（固定版本，不跟着 latest 走）

step() { printf '\n\033[36m== %s\033[0m\n' "$1"; }
warn() { printf '\033[33m!! %s\033[0m\n' "$1"; }
die() { printf '\033[31m安装失败：%s\033[0m\n' "$1" >&2; exit 1; }

# ask "问题" 默认值 → 回答（-y 或者没有终端时用默认值）。提示写到 stderr，回答写到 stdout。
ask() {
    local answer=""
    if [ "$YES" = 1 ] || ! { : < /dev/tty; } 2>/dev/null; then
        printf '%s [%s]\n' "$1" "$2" >&2
        echo "$2"
        return
    fi
    read -r -p "$1 [$2] " answer < /dev/tty || true
    echo "${answer:-$2}"
}
yes_no() { case "$(ask "$1 (y/n)" "$2")" in [Yy]*) return 0 ;; *) return 1 ;; esac; }

[ -f "$SRC/run_server.py" ] || die "找不到 $SRC/run_server.py：请在仓库文件夹里运行 ./install.sh"
SAVED_DATA=""
SAVED_PORT=""
if [ -f "$CONF" ]; then
    # shellcheck disable=SC1090
    . "$CONF"
fi
if [ -z "$DATA" ] && [ -n "$SAVED_DATA" ] && [ ! -f "$SAVED_DATA/$MARKER" ]; then
    die "原移动数据目录未就绪，请检查挂载点。不会创建空数据库。"
fi
DATA="${DATA:-$SAVED_DATA}"
PORT="${PORT:-${SAVED_PORT:-8781}}"

# ---------------------------------------------------------------- 程序和 Python 环境
step "停掉正在运行的旧版本（如果有）"
systemctl --user stop note4-mobile.service 2>/dev/null || true

step "复制程序到 $SERVER"
mkdir -p "$SERVER"
rm -rf "$SERVER/bundled_firmware"
(cd "$SRC" && tar cf - --exclude=__pycache__ --exclude=./data --exclude=./.venv --exclude=./tests .) | (cd "$SERVER" && tar xf -)

step "准备 Python 环境"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
    echo "安装 uv（Python 包管理器，装在你的用户目录里）…"
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" | sh
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- "https://astral.sh/uv/$UV_VERSION/install.sh" | sh
    else
        die "需要 curl 或 wget 来下载 uv：sudo apt install -y curl"
    fi
fi
[ -x "$PY" ] || uv venv --python 3.12 "$SERVER/.venv"
# 依赖按 requirements-lock.txt 装：每个包（包括间接依赖）的版本和 SHA-256 都定死，PyPI 上被换了包也装不进来

uv pip install --python "$PY" --require-hashes -r "$SERVER/requirements-lock.txt"

# ---------------------------------------------------------------- 数据文件夹（和 Windows 共用）
# 把 NTFS 分区 $1 写进 /etc/fstab（开机自动挂载）并挂好。输出挂载点。
fstab_mount() {
    local dev="$1" uuid label mp fstype opts current
    uuid="$(lsblk -no UUID "$dev" | head -n1)"
    label="$(lsblk -no LABEL "$dev" | head -n1)"
    [ -n "$uuid" ] || die "$dev 没有 UUID，没法写进 /etc/fstab"
    # UUID=… / UUID="…" / /dev/disk/by-uuid/… / 设备名 都算已经写过（不要重复挂载）
    mp="$(awk -v uuid="$uuid" -v dev="$dev" '
        $1 == "UUID=" uuid || $1 == "UUID=\"" uuid "\"" || $1 == "/dev/disk/by-uuid/" uuid || $1 == dev {
            gsub(/\\040/, " ", $2); print $2; exit
        }' "$FSTAB")"
    if [ -n "$mp" ]; then
        echo "$FSTAB 里已经有这个分区：挂在 $mp" >&2
    else
        mp="$MNT_ROOT/$(printf '%s' "${label:-windows}" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9_-' '_')"
        if command -v ntfs-3g >/dev/null 2>&1 || [ -x /sbin/mount.ntfs-3g ] || [ -x /usr/sbin/mount.ntfs-3g ]; then
            fstype="ntfs-3g"; opts="uid=$(id -u),gid=$(id -g),umask=077,windows_names,nofail,x-systemd.device-timeout=10s"
        else
            fstype="ntfs3"; opts="uid=$(id -u),gid=$(id -g),umask=077,nofail,x-systemd.device-timeout=10s"
        fi
        echo "要把 $dev（${label:-没有卷标}）写进 $FSTAB，开机自动挂到 $mp：" >&2
        echo "  UUID=$uuid $mp $fstype $opts 0 0" >&2
        yes_no "写进去吗？（会问 sudo 密码，原文件先备份成 $FSTAB.note4-backup）" y ||
            die "没写 /etc/fstab：可以自己把分区挂好，再运行 ./install.sh --data <文件夹> --no-fstab"
        sudo cp -n "$FSTAB" "$FSTAB.note4-backup"
        sudo mkdir -p "$mp"
        printf '# %s 的数据分区（和 Windows 共用）\nUUID=%s %s %s %s 0 0\n' "$APP" "$uuid" "$mp" "$fstype" "$opts" |
            sudo tee -a "$FSTAB" >/dev/null
        sudo systemctl daemon-reload 2>/dev/null || true
    fi
    current="$(findmnt -rno TARGET "$dev" 2>/dev/null | head -n1 || true)"
    if [ -n "$current" ] && [ "$current" != "$mp" ]; then
        echo "先从 $current 卸下来（文件管理器自动挂的），改挂到 $mp" >&2
        udisksctl unmount -b "$dev" >/dev/null 2>&1 || sudo umount "$dev"
    fi
    if ! findmnt -rno TARGET "$mp" >/dev/null 2>&1; then
        sudo mkdir -p "$mp"
        sudo mount "$mp" >&2 || die "挂不上 $dev。多半是 Windows 没有完全关机（快速启动或休眠）：回到 Windows 运行一次安装程序（会关掉快速启动），用「关机」关掉 Windows 再进 Ubuntu"
    fi
    echo "$mp"
}

# 问用户数据文件夹放哪。输出文件夹路径。
choose_data() {
    local devs=() mps=() descs=() n=0 i choice mp dev line default=1
    while read -r dev fstype; do
        [ "$fstype" = "ntfs" ] || continue
        devs+=("$dev")
        mps+=("$(findmnt -rno TARGET "$dev" 2>/dev/null | head -n1 || true)")
        descs+=("$(lsblk -no LABEL,SIZE "$dev" 2>/dev/null | head -n1 | xargs)")
    done < <(lsblk -rpno NAME,FSTYPE 2>/dev/null || true)
    n=${#devs[@]}
    if [ "$n" -gt 0 ]; then
        echo "数据文件夹要放在 Windows 也能读写的 NTFS 分区上。找到这些 NTFS 分区：" >&2
        for i in $(seq 0 $((n - 1))); do
            line="  $((i + 1))) ${devs[$i]}  ${descs[$i]}"
            if [ -n "${mps[$i]}" ]; then
                line="$line  挂在 ${mps[$i]}"
                if [ -f "${mps[$i]}/$FOLDER/$MARKER" ]; then
                    line="$line  ← 里面有 $FOLDER（Windows 那边装过）"
                    default=$((i + 1))
                fi
            else
                line="$line  没挂载"
            fi
            echo "$line" >&2
        done
        choice="$(ask "选哪个分区（填数字），或者直接输入一个文件夹路径" "$default")"
    else
        warn "没找到 NTFS 分区。" >&2
        choice="$(ask "数据文件夹（和 Windows 共用的那个，挂载后的路径）" "$HOME/$FOLDER")"
    fi
    if [[ "$choice" =~ ^[0-9]+$ ]] && [ "$choice" -ge 1 ] && [ "$choice" -le "$n" ]; then
        dev="${devs[$((choice - 1))]}"
        if [ "$NO_FSTAB" = 1 ]; then
            mp="${mps[$((choice - 1))]}"
            [ -n "$mp" ] || die "$dev 没挂载：去掉 --no-fstab，或者自己挂好再装"
        else
            mp="$(fstab_mount "$dev")"
        fi
        echo "$mp/$FOLDER"
    else
        echo "$choice"
    fi
}

step "数据文件夹（和 Windows 共用）"
if [ -n "$DATA" ]; then
    echo "用 $DATA"
else
    DATA="$(choose_data)"
fi
DATA="${DATA%/}"
case "$(findmnt -rno FSTYPE -T "$DATA" 2>/dev/null || findmnt -rno FSTYPE -T "$(dirname "$DATA")" 2>/dev/null || true)" in
    ntfs*|fuseblk) ;;
    *) warn "$DATA 不在 NTFS 分区上：Windows 读不到它，两个系统就不是同一份数据了。" ;;
esac
out="$("$PY" "$SERVER/run_server.py" --init-data "$DATA")" || die "数据文件夹用不了：$out"
echo "数据文件夹：$DATA"
legacy="${XDG_DATA_HOME:-$HOME/.local/share}/note4-work/server"
if [ -f "$legacy/run_server.py" ]; then
    warn "检测到旧工作版，请先卸载旧工作版并保留数据，避免两个后端同时运行。"
fi
if [ -z "$IMPORT_WORK" ] && [ -f "$legacy/data/fridge.db" ] && [ ! -e "$DATA/note4.db" ] &&
    yes_no "从旧工作版复制计划、待办和备忘？保留原库，不复制密钥和配对信息" n; then
    IMPORT_WORK="$legacy/data/fridge.db"
fi
if [ -n "$IMPORT_WORK" ]; then
    "$PY" "$SERVER/run_server.py" --import-work "$IMPORT_WORK" --data "$DATA" || die "导入失败，原数据库保留"
fi
mkdir -p "$CONF_DIR"
printf 'SAVED_DATA=%q\nSAVED_PORT=%q\n' "$DATA" "$PORT" > "$CONF"

# ---------------------------------------------------------------- 字体、串口、钩子
step "中文字体"
if (cd "$SERVER" && "$PY" -c "import sys; from app import render; sys.exit(0 if render.font_path('regular') else 1)"); then
    echo "有了：$(cd "$SERVER" && "$PY" -c "from app import render; print(render.font_path('regular'))")"
else
    echo "没有中文字体，安装 fonts-noto-cjk（屏幕上的中文要用）"
    sudo apt-get install -y fonts-noto-cjk || warn "装字体失败：设备屏幕上的中文会显示成方块，之后可以手动 sudo apt install fonts-noto-cjk"
fi

step "USB 串口权限（配对用）"
if id -nG "$USER" | grep -qw dialout; then
    echo "已经在 dialout 组里"
elif sudo usermod -aG dialout "$USER"; then
    echo "已把 $USER 加进 dialout 组：注销重新登录后生效（之前配对会提示没有串口权限）"
else
    warn "没加成：配对前请运行 sudo usermod -aG dialout $USER 然后重新登录"
fi

step "Codex 状态钩子"
(cd "$SERVER" && "$PY" -m app.hooks_setup install --port "$PORT")

# ---------------------------------------------------------------- 自动运行
step "登录后自动运行（systemd 用户服务 note4-mobile）"
mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<EOF
[Unit]
Description=$APP backend (port $PORT)
After=network-online.target

[Service]
WorkingDirectory=$SERVER
Environment=FRIDGE_PROFILE=work
Environment=PYTHONUTF8=1
ExecStart="$PY" "$SERVER/run_server.py" --port $PORT --data "$DATA"
# 数据分区还没挂上、或者只读时 run_server.py 退出（代码 2），过一会儿再试
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now note4-mobile.service

step "启动"
ok=0
for _ in $(seq 1 60); do
    sleep 0.5
    if "$PY" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$PORT/healthz', timeout=2)" 2>/dev/null; then
        ok=1
        break
    fi
done
[ "$ok" = 1 ] || die "后端没起来，看日志：journalctl --user -u note4-mobile -n 50"
printf '\033[32m后端在运行：http://127.0.0.1:%s\033[0m\n' "$PORT"
if command -v ufw >/dev/null 2>&1 && sudo -n ufw status 2>/dev/null | grep -q "Status: active"; then
    echo "ufw 防火墙开着：sudo ufw allow from 192.168.0.0/16 to any port $PORT proto tcp（按你的局域网网段改）"
fi
echo "请在本系统的 Codex CLI 输入 /hooks，核对并信任标有 note4-mobile 的 8 条钩子，重新打开会话。"
echo "接下来：网页“设置”里填 DeepSeek API key（语音与指令共用，和 Windows 共用一份数据的话已经填过了）。"
echo "设备在 Windows 里配对过就不用再配；还没配过的话，用 USB 线插上设备，在“配对设备”页点配对。"
command -v xdg-open >/dev/null 2>&1 && xdg-open "http://127.0.0.1:$PORT/" >/dev/null 2>&1 || true
