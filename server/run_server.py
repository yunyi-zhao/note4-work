"""工作版后端的启动入口（Windows 和 Ubuntu 通用）。安装脚本把它注册成登录后自动运行：
Windows 是“启动”文件夹里的快捷方式（pythonw，不开窗口），Ubuntu 是 systemd 用户服务 note4-work。

  python run_server.py [--port 8780]   # 也可以用环境变量 FRIDGE_PORT
  浏览器打开 http://127.0.0.1:8780

没有控制台窗口时（pythonw）日志写到 data/server.log。端口已经被占着（已经在运行）就直接退出。
"""

from __future__ import annotations

import os
import site
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAX_LOG = 5 * 1024 * 1024


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> int:
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    addons = ROOT.parent / "addons"  # Windows：install_agent_sdk.ps1 装的 Claude Agent SDK（拍小票核对超市网站用）
    if addons.is_dir():
        # addsitedir 放在最后（和自带的包重复的用自带的），还会处理 .pth（pywin32 靠它找 DLL，mcp 要用）
        site.addsitedir(str(addons))
    os.environ.setdefault("FRIDGE_PROFILE", "work")
    port = int(os.environ.get("FRIDGE_PORT", "8780"))
    if "--port" in sys.argv[1:-1]:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    os.environ["FRIDGE_PORT"] = str(port)
    if sys.stdout is None or sys.stderr is None or os.environ.get("FRIDGE_LOG_FILE") == "1":
        log = ROOT / "data" / "server.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists() and log.stat().st_size > MAX_LOG:
            log.replace(log.with_suffix(".log.1"))
        f = open(log, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - 进程结束才关
        sys.stdout = sys.stderr = f
    if _port_busy(port):
        print(f"port {port} is already in use - backend already running?", flush=True)
        return 0
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=port, log_level="info", use_colors=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
