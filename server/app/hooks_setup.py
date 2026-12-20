"""把 Claude Code 状态钩子写进 ~/.claude/settings.json（Windows 和 Ubuntu 的安装脚本调用，两个系统各有各的设置文件）。

  python -m app.hooks_setup install [--port 8781]
  python -m app.hooks_setup uninstall
  python -m app.hooks_setup status

每个事件一个后台运行（async）的命令钩子，把钩子输入 POST 到 http://127.0.0.1:端口/api/claude/hook?event=…，
失败也返回 0（后端没开时 Claude Code 不报错、不变慢）。有 curl 用 curl，没有（Ubuntu 默认没装）就用本目录的
hook_post.py。只增删我们自己的那几条（命令里带 note4-mobile 标记；第一版没带标记，按端口 8781 认），
墨水屏助手家用版 / 工作版的钩子（也是 POST 到 /api/claude/hook，只是端口不同）和别的钩子、设置原样保留；
第一次改之前把原文件备份成 settings.json.note4-backup。设置文件不是合法 JSON 时不动它，报错退出。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import product
else:  # python app/hooks_setup.py
    import product  # type: ignore[no-redef]

EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Notification", "Stop", "SessionEnd")
TAG = "note4-mobile"  # 只认带这个标记的钩子：同一台电脑上可能还装着墨水屏助手（8780），它的钩子不能动
SERVER_DIR = Path(__file__).resolve().parent.parent


def settings_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "settings.json"


def _q(s: str) -> str:
    """给 bash 用的双引号（Claude Code 在 Windows 上也用 Git Bash 跑钩子）。"""
    return '"' + s.replace("\\", "/").replace('"', '\\"') + '"'


def hook_command(event: str, port: int, curl: str | None = None, python: str | None = None) -> str:
    curl = curl if curl is not None else shutil.which("curl")
    if curl:
        return (f'curl -s -m 3 -o /dev/null -H "Content-Type: application/json" --data-binary @- '
                f'"http://127.0.0.1:{port}/api/claude/hook?event={event}&app={TAG}" || true')
    py = python or sys.executable
    return f"{_q(py)} {_q(str(SERVER_DIR / 'hook_post.py'))} {event} {port} {TAG} || true"


def _ours(hook: Any, ports: tuple[int, ...] = ()) -> bool:
    """我们的钩子：带 TAG 标记的；或者第一版（2026-12-14 v2026.12.14-1907，没带标记）写的、发到 ports 里端口的。"""
    if not isinstance(hook, dict):
        return False
    cmd = str(hook.get("command", "")).strip()
    # 按 hook_command 生成的结尾认，不是“命令里有 note4-mobile 就算”（python ~/code/note4-mobile/x.py 是别人的）
    if cmd.endswith(f'&app={TAG}" || true') or cmd.endswith(f" {TAG} || true"):
        return True
    return any(f"127.0.0.1:{p}/api/claude/hook" in cmd or ("hook_post.py" in cmd and f" {p} || true" in cmd)
               for p in ports)


def remove_ours(settings: dict[str, Any], ports: tuple[int, ...] = (product.DEFAULT_PORT,)) -> int:
    """去掉我们的钩子，返回去掉了几条。别人的钩子、空出来以外的分组都不动。"""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    removed = 0
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept = []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                before = len(g["hooks"])
                g["hooks"] = [h for h in g["hooks"] if not _ours(h, ports)]
                removed += before - len(g["hooks"])
                if not g["hooks"]:
                    continue
            kept.append(g)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)
    return removed


def add_ours(settings: dict[str, Any], port: int, **kw: Any) -> None:
    hooks = settings.setdefault("hooks", {})
    for event in EVENTS:
        hooks.setdefault(event, []).append(
            {"hooks": [{"type": "command", "command": hook_command(event, port, **kw), "timeout": 5, "async": True}]})


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8-sig")
    if not text.strip():
        return {}
    data = json.loads(text)  # 不是合法 JSON：让调用方报错，不覆盖
    if not isinstance(data, dict):
        raise ValueError("settings.json 的最外层不是一个对象")
    return data


def _save(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name(path.name + ".note4-backup")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if path.exists():  # 保留原来的权限（settings.json 里可能有 env 里的密钥，原来是 0600 就还是 0600）
        os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
    os.replace(tmp, path)


def install(port: int = product.DEFAULT_PORT, path: Path | None = None) -> Path:
    path = path or settings_path()
    data = _load(path)
    remove_ours(data, (port, product.DEFAULT_PORT))
    add_ours(data, port)
    _save(path, data)
    return path


def uninstall(path: Path | None = None) -> int:
    path = path or settings_path()
    data = _load(path)
    n = remove_ours(data)
    if n:
        _save(path, data)
    return n


def installed(path: Path | None = None) -> list[str]:
    """装了我们钩子的事件。"""
    data = _load(path or settings_path())
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    return [e for e, groups in hooks.items() if isinstance(groups, list) and
            any(_ours(h, (product.DEFAULT_PORT,)) for g in groups if isinstance(g, dict) for h in g.get("hooks", []) or [])]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=f"Claude Code 状态钩子（{product.NAME}）")
    ap.add_argument("action", choices=("install", "uninstall", "status"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("FRIDGE_PORT", str(product.DEFAULT_PORT))))
    args = ap.parse_args(argv)
    try:
        if args.action == "install":
            p = install(args.port)
            print(f"已写入 Claude Code 钩子：{p}（{len(EVENTS)} 个事件，端口 {args.port}）")
        elif args.action == "uninstall":
            print(f"已去掉 {uninstall()} 条钩子")
        else:
            events = installed()
            print("已安装：" + ", ".join(events) if events else "没有安装")
    except (ValueError, OSError) as exc:
        print(f"没有改动 {settings_path()}：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
