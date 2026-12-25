"""Codex 命令钩子。只向本机发送识别会话所需的元数据，后端未运行时静默退出。"""

from __future__ import annotations

import http.client
import json
import sys
from pathlib import PureWindowsPath

EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest",
          "PostToolUse", "Stop", "Interrupt", "SessionEnd")


def metadata(payload: dict, event: str) -> dict | None:
    if event not in EVENTS or payload.get("hook_event_name", event) != event:
        return None
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not sid or payload.get("agent_id") or payload.get("parent_thread_id"):
        return None
    # 只要项目名。server、src 等通用目录再带一级，丢掉盘符和用户目录。
    path = PureWindowsPath(str(payload.get("cwd") or ""))
    project = path.name
    if project.lower() in {"server", "src", "app", "backend", "frontend", "firmware", "web", "client", "api", "main"}:
        if path.parent.name:
            project = f"{path.parent.name}/{project}"
    data = {"hook_event_name": event, "session_id": sid[:100], "project": project[:60],
            "turn_id": str(payload.get("turn_id") or "")[:100]}
    if event == "UserPromptSubmit":
        data["by_user"] = not str(payload.get("prompt") or "").lstrip().startswith(
            ("<task-notification>", "<scheduled-task>", "<<autonomous-loop", "<automation"))
    return data


def main() -> None:
    try:
        event, port, _tag = sys.argv[1:4]
        data = metadata(json.load(sys.stdin.buffer), event)
        if data is None:
            return
        # 不使用代理、不跟随重定向、不输出任何内容，也不对权限请求作出决定。
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=0.45)
        try:
            conn.request("POST", "/api/codex/hook", json.dumps(data).encode("ascii"),
                         {"Content-Type": "application/json"})
            conn.getresponse().close()
        finally:
            conn.close()
    except Exception:
        return


if __name__ == "__main__":
    main()
