"""NOTE4 移动工作助手后端的启动入口（Windows 和 Ubuntu 通用）。安装脚本把它注册成登录后自动运行：
Windows 是“启动”文件夹里的快捷方式（pythonw，不开窗口），Ubuntu 是 systemd 用户服务 note4-mobile。

  python run_server.py [--port 8781] [--data <数据文件夹>]
  python run_server.py --init-data <数据文件夹>     # 安装脚本用：建文件夹、放标记文件、检查能不能写
  python run_server.py --import-work <旧工作库> --data <新数据文件夹>  # 仅导入待办、计划和备忘
  python run_server.py --remove-data <数据文件夹>   # 卸载脚本用：只删我们写的文件，文件夹空了才删文件夹
  浏览器打开 http://127.0.0.1:8781

--data 是两个系统共用的数据文件夹（数据库、推送的固件、字库），双系统笔记本上一般在 Windows 的 NTFS 分区里，
Ubuntu 挂载它。也可以用环境变量 NOTE4_DATA。都没给时用 server/data（开发用）。
- 文件夹里要有安装脚本放的标记文件 .note4-data。没有（分区还没挂上、挂错了地方）就等最多 2 分钟，
  还没有就退出（Ubuntu 的 systemd 过一会儿再启动它），绝不在空的挂载点上新建数据库。
- 写不进去（Windows 没有完全关机，NTFS 分区被 Ubuntu 只读挂载）也退出，并写明原因。
日志写在安装目录的 logs/server.log（每个系统各写各的，不放共用文件夹）。端口已经被占着（已经在运行）就直接退出。
"""

from __future__ import annotations

import os
import socket
import sqlite3
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app import product  # noqa: E402

MAX_LOG = 5 * 1024 * 1024
DATA_WAIT_S = 120.0
EXIT_NO_DATA = 2
EXIT_PORT_BUSY = 3


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _arg(name: str) -> str | None:
    args = sys.argv[1:]
    if name in args[:-1]:
        return args[args.index(name) + 1]
    return None


def writable(folder: Path) -> str | None:
    """能写就返回 None，否则返回原因。"""
    probe = folder / f".write-test-{uuid.uuid4().hex[:8]}"
    try:
        probe.write_bytes(b"ok")
        probe.unlink()
        return None
    except OSError as exc:
        why = f"{type(exc).__name__}: {exc}"
        if os.name != "nt":
            why += ("（如果它在 Windows 的分区上：多半是 Windows 没有完全关机（快速启动或休眠），"
                    "Ubuntu 只能只读挂载。回 Windows 关掉快速启动，再正常关机）")
        return why


def check_data_dir(folder: Path, wait_s: float = DATA_WAIT_S) -> str | None:
    """数据文件夹能用就返回 None，否则返回原因。标记文件没出现就等一会儿（开机时分区可能还没挂上）。"""
    marker = folder / product.DATA_MARKER
    deadline = time.monotonic() + wait_s
    while not marker.is_file():
        if time.monotonic() >= deadline:
            if folder.is_dir():
                return (f"{folder} 里没有标记文件 {product.DATA_MARKER}：不像是安装时选的那个数据文件夹"
                        "（分区没挂上、挂到了别的地方？）")
            return f"找不到数据文件夹 {folder}（分区没挂上？）"
        time.sleep(2)
    return writable(folder)


def unsafe_data_dir(folder: Path) -> str | None:
    """不能当数据文件夹的地方（卸载时“连数据一起删”会删到别的东西）。返回原因或 None。
    已经有标记文件的（升级、另一个系统里装过）照用。"""
    if (folder / product.DATA_MARKER).is_file():
        return None
    f = folder.resolve() if folder.exists() else folder.absolute()
    if f == Path(f.anchor) or (f.is_dir() and os.path.ismount(f)):
        return f"{f} 是整个分区（盘符根目录 / 挂载点）：在它下面用一个单独的文件夹，比如 {f / product.WINDOWS_DIR}"
    if f == Path.home().resolve():
        return "不能直接用你的用户目录：在它下面用一个单独的文件夹"
    if f.is_dir() and not (f / product.DATA_MARKER).exists() and any(f.iterdir()):
        return f"{f} 里已经有别的文件了：选一个新的或者空的文件夹"
    return None


def init_data_dir(folder: Path) -> str | None:
    """安装脚本用：建好数据文件夹并放标记文件。返回 None 或失败原因。"""
    why = unsafe_data_dir(folder)
    if why:
        return why
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"建不了 {folder}：{exc}"
    why = writable(folder)
    if why:
        return why
    marker = folder / product.DATA_MARKER
    if not marker.exists():
        marker.write_text(f"{product.NAME} 的数据文件夹（Windows 和 Ubuntu 共用）。别删这个文件。\n",
                          encoding="utf-8")
    return None


def remove_data_dir(folder: Path) -> str:
    """卸载时“连数据一起删”：只删我们自己写的文件（数据库、推送的固件、字库、标记文件），
    文件夹空了才删文件夹。以前是整个文件夹递归删除，文件夹选错了（比如整个分区）就会删光。"""
    if not (folder / product.DATA_MARKER).is_file():
        return f"{folder} 里没有标记文件 {product.DATA_MARKER}，不是我们的数据文件夹，没删"
    for suffix in ("", "-wal", "-shm", "-journal"):
        (folder / (product.DB_NAME + suffix)).unlink(missing_ok=True)
    for f in [*folder.glob("offline_font_*.bin"), *folder.glob(".write-test-*")]:
        f.unlink(missing_ok=True)
    fw = folder / "firmware"
    if fw.is_dir():
        for f in fw.glob("*.bin"):
            f.unlink(missing_ok=True)
        try:
            fw.rmdir()
        except OSError:
            pass
    (folder / product.DATA_MARKER).unlink(missing_ok=True)
    try:
        folder.rmdir()
    except OSError:
        return f"数据删掉了；{folder} 里还有别的文件，文件夹留着"
    return f"已删除数据文件夹 {folder}"


def _alert(text: str) -> None:
    """没有控制台时告诉用户（Windows 弹窗；Ubuntu 有 notify-send 就发通知）。"""
    try:
        if os.name == "nt":
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, text, product.NAME, 0x30)
        else:
            import shutil
            import subprocess

            if shutil.which("notify-send"):
                subprocess.run(["notify-send", product.NAME, text], timeout=5, check=False)
    except Exception:  # noqa: BLE001 - 只是提示
        pass


def main() -> int:
    os.chdir(ROOT)
    init = _arg("--init-data")
    if init:
        why = init_data_dir(Path(init).expanduser())
        print(why or f"OK {Path(init).expanduser()}")
        return 1 if why else 0
    if "--import-work" in sys.argv:
        from app.import_work import import_work

        source, data_dir = _arg("--import-work"), _arg("--data")
        if not source or not data_dir:
            print("需要 --import-work <工作版数据库> --data <新数据文件夹>")
            return 1
        try:
            todos, memos = import_work(Path(source).expanduser(), Path(data_dir).expanduser())
        except (OSError, sqlite3.Error, ValueError) as exc:
            print(f"导入失败：{exc}")
            return 1
        print(f"已导入 {todos} 项待办和计划、{memos} 条备忘，请在设置页填写 DeepSeek API key 并重新配对。")
        return 0
    remove = _arg("--remove-data")
    if remove:  # 卸载脚本用
        print(remove_data_dir(Path(remove).expanduser()))
        return 0

    os.environ.setdefault("FRIDGE_PROFILE", "work")
    port = int(_arg("--port") or os.environ.get("FRIDGE_PORT", str(product.DEFAULT_PORT)))
    os.environ["FRIDGE_PORT"] = str(port)

    no_console = sys.stdout is None or sys.stderr is None
    if no_console or os.environ.get("FRIDGE_LOG_FILE") == "1":
        log_dir = Path(os.environ.get("NOTE4_LOG_DIR") or ROOT.parent / "logs")
        log_dir.mkdir(parents=True, exist_ok=True)
        log = log_dir / "server.log"
        if log.exists() and log.stat().st_size > MAX_LOG:
            log.replace(log.with_suffix(".log.1"))
        f = open(log, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - 进程结束才关
        sys.stdout = sys.stderr = f

    data = _arg("--data") or os.environ.get("NOTE4_DATA", "")
    if data:
        folder = Path(data).expanduser()
        why = check_data_dir(folder)
        if why:
            print(f"data folder not usable: {why}", flush=True)
            if no_console:
                _alert(f"数据文件夹用不了，后端没有启动：\n{why}")
            return EXIT_NO_DATA
        os.environ["FRIDGE_DB"] = str(folder / product.DB_NAME)
        print(f"data folder: {folder}", flush=True)

    if _port_busy(port):
        # 不当成正常退出：Ubuntu 的 systemd（Restart=on-failure）过一会儿会再试。端口被别的程序占着的话，
        # Claude Code 钩子的数据会发给那个程序，所以要让人看得见
        print(f"port {port} is already in use - backend already running, or another program holds it", flush=True)
        return EXIT_PORT_BUSY
    import uvicorn

    # proxy_headers=False：不信 X-Forwarded-For，request.client 就是真正连进来的那一端
    # （否则本机上的反向代理带个 X-Forwarded-For: 127.0.0.1 就能冒充“本机”）
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, log_level="info", use_colors=False, proxy_headers=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
