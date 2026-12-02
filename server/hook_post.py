"""Claude Code 钩子：把钩子的输入 JSON 原样 POST 给本机后端（没装 curl 的 Ubuntu 用它代替 curl）。

  python hook_post.py <事件名> [端口]

只用标准库，3 秒超时，任何错误都安静地退出 0：后端没开时 Claude Code 不报错、不变慢。
"""

import sys
import urllib.request


def main() -> None:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    port = sys.argv[2] if len(sys.argv) > 2 else "8780"
    try:
        data = sys.stdin.buffer.read()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/claude/hook?event={event}", data=data,
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:  # noqa: BLE001 - 钩子失败不能影响 Claude Code
        pass


if __name__ == "__main__":
    main()
