"""发布用的公共部分：要打包的文件、固件检查、泄露检查。build_exe.py 和 release.py 都用它。

打包的是 server/ 里的 app、assets、bundled_firmware（通用固件，后端启动时自动推给设备）、启动脚本和依赖清单。
不带 data/（数据库、key）和测试。

泄露检查（仓库是公开的）：仓库里的文件、要打进安装程序的文件里不能有墨水屏家用版的 Wi-Fi / 令牌、
任何本地数据库里的 key 和设备令牌、这台电脑的用户目录、邮箱地址。只报文件名，不输出内容。
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / "server"
FIRMWARE = REPO / "firmware"
INSTALLER = REPO / "installer"
DIST = REPO / "dist"
DEFAULT_FW = FIRMWARE / "build-generic" / "note4_fridge.bin"
BUNDLE_DIR = SERVER / "bundled_firmware"
SERVER_FILES = ["run_server.py", "hook_post.py", "requirements-server.txt"]
SERVER_DIRS = ["app", "assets", "bundled_firmware"]
SKIP_PARTS = {"__pycache__", ".pytest_cache"}

# 墨水屏家用版（同一台开发电脑上）：它的固件配置里有家里的 Wi-Fi 和设备令牌，数据库里有 key
HOME_FW_HEADER = Path(r"C:\dev\note4\fridge-firmware\main\fridge_config_local.h")
HOME_DB = Path.home() / "Desktop" / "My Projects" / "墨水屏" / "fridge" / "server" / "data" / "fridge.db"
KEY_PATTERNS = [re.compile(rb"sk-ant-[A-Za-z0-9_-]{16,}"), re.compile(rb"\bsk-[A-Za-z0-9]{32,}"),
                re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}"),
                re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")]  # 固件签名私钥（firmware/ota_signing_key.pem）
EMAIL_OK = {b"git@github.com"}


def server_files() -> Iterator[tuple[Path, str]]:
    """(源文件, server/ 下的相对路径)。"""
    for name in SERVER_FILES:
        yield SERVER / name, name
    for d in SERVER_DIRS:
        for f in sorted((SERVER / d).rglob("*")) if (SERVER / d).is_dir() else []:
            if f.is_file() and not SKIP_PARTS & set(f.parts):
                yield f, f.relative_to(SERVER).as_posix()


def bundled_firmware() -> Path | None:
    bins = sorted(BUNDLE_DIR.glob("*.bin")) if BUNDLE_DIR.is_dir() else []
    if len(bins) > 1 or (bins and not bins[0].name.startswith("note4-mobile-")):
        raise SystemExit("只允许打包一份移动固件")
    return bins[0] if bins else None


def home_firmware_secrets() -> list[bytes]:
    """家用版固件里会有的字样：mDNS 名，以及 fridge_config_local.h 里的 Wi-Fi 名、密码和令牌。"""
    found = [b"note4-fridge\x00"]
    if HOME_FW_HEADER.is_file():
        text = HOME_FW_HEADER.read_text(encoding="utf-8", errors="replace")
        for key in ("FRIDGE_WIFI_SSID", "FRIDGE_WIFI_PASSWORD", "FRIDGE_DEVICE_TOKEN"):
            m = re.search(rf'#define\s+{key}\s+"([^"]+)"', text)
            if m and len(m.group(1)) >= 4:
                found.append(m.group(1).encode())
        m = re.search(r"FRIDGE_WIFI_EXTRA_SSIDS\s*\{([^}]*)\}", text)
        if m:
            found += [s.encode() for s in re.findall(r'"([^"]{4,})"', m.group(1))]
    return found


def check_firmware(data: bytes) -> str:
    """是本项目的通用固件就返回版本号，否则退出。"""
    sys.path.insert(0, str(SERVER))
    from app import ota

    img = ota.parse(data)
    if img.project != ota.PROJECT_NAME or not ota.VERSION_RE.match(img.version):
        raise SystemExit(f"不是本项目的固件（{img.project} {img.version}）")
    if any(s in data for s in home_firmware_secrets()):
        raise SystemExit("这份固件里编译进了 Wi-Fi / 令牌（家用版的固件？）。用 tools\\build_firmware.ps1 编译通用固件")
    # 签名块（Secure Boot V2 格式）在最后一个 4 KB 扇区开头：0xE7、版本 2。没签名的固件设备会拒收
    if len(data) < 4096 or len(data) % 4096 or data[-4096] != 0xE7 or data[-4095] != 0x02:
        raise SystemExit("固件没有签名：用 tools\\build_firmware.ps1 编译（要 firmware\\ota_signing_key.pem）")
    return img.version


def _db_secrets(path: Path) -> list[bytes]:
    if not path.is_file():
        return []
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT value FROM settings WHERE key IN ('anthropic_api_key', 'deepseek_api_key', "
                            "'offline_deepseek_key', 'device_token', 'web_token')").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    return [r[0].encode() for r in rows if r[0] and len(r[0]) >= 8]


def local_secrets() -> list[bytes]:
    found = home_firmware_secrets()[1:]  # mDNS 名 note4-fridge 在代码里出现是正常的
    for db in (HOME_DB, SERVER / "data" / "fridge.db", *(SERVER / "data").glob("*.db")):
        found += _db_secrets(db)
    home = str(Path.home())
    found += [home.encode(), home.replace("\\", "/").encode(), home.replace("\\", "\\\\").encode()]
    return found


def repo_files() -> list[Path]:
    """git 管着的文件，加上还没提交、也没被忽略的文件。"""
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         capture_output=True, check=True).stdout
    return [REPO / p for p in out.decode("utf-8").split("\0") if p and (REPO / p).is_file()]


def leak_check(paths: list[Path]) -> list[str]:
    """有问题的文件（只说是什么问题，不输出内容）。"""
    secrets = local_secrets()
    bad = []
    for p in paths:
        data = p.read_bytes()
        rel = p.relative_to(REPO).as_posix() if p.is_relative_to(REPO) else str(p)
        if any(s in data for s in secrets):
            bad.append(f"{rel}：含这台电脑上的 key / 令牌 / Wi-Fi / 用户目录")
        elif p.suffix != ".bin":
            for pat in KEY_PATTERNS:
                hits = [m.group(0) for m in pat.finditer(data) if m.group(0) not in EMAIL_OK and b"test" not in m.group(0)]
                if hits:
                    bad.append(f"{rel}：像是 API key 或邮箱地址")
                    break
    return bad
