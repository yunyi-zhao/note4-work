"""维护 NOTE4 在 $CODEX_HOME/hooks.json 的事件钩子。保留其他工具和另一台屏的配置。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from hook_post import EVENTS

SERVER_DIR = Path(__file__).resolve().parent.parent
TAG = "note4-mobile"
DEFAULT_PORT = 8781


def settings_path() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"


def legacy_settings_path() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def hook_command(event: str, port: int, *, python: str | None = None, windows: bool | None = None) -> str:
    if event not in EVENTS or not 1 <= port <= 65535:
        raise ValueError("事件名或端口无效")
    exe = python or sys.executable
    if Path(exe).name.lower() == "pythonw.exe":
        exe = str(Path(exe).with_name("python.exe"))
    script = str(SERVER_DIR / "hook_post.py")
    args = [exe, "-I", "-B", "-S", script, event, str(port), TAG]
    if windows is None:
        windows = os.name == "nt"
    if windows:
        # Codex 在 Windows 上用 PowerShell 解释命令。路径中的空格和单引号必须保留。
        def quote(s: str) -> str:
            return "'" + s.replace("'", "''") + "'"

        return f"& {quote(exe)} -I -B -S {quote(script)} {event} {port} {TAG}"
    return shlex.join(args)


def _ours(hook: Any) -> bool:
    if not isinstance(hook, dict) or hook.get("type") != "command":
        return False
    cmd = str(hook.get("command", "")).strip()
    return bool(re.search(r"[/\\]hook_post\.py['\"]? \w+ \d+ " + TAG + r"$", cmd))


def _legacy(hook: Any) -> bool:
    """只匹配旧安装程序生成的命令。旧版未加标签时按本产品默认端口识别。"""
    if not isinstance(hook, dict) or hook.get("type") != "command":
        return False
    cmd = str(hook.get("command", "")).strip()
    if cmd.startswith("curl ") and "--data-binary @-" in cmd:
        m = re.search(r'"http://127\.0\.0\.1:(\d+)/api/claude/hook\?event=\w+(?:&app=([\w-]+))?" \|\| true$', cmd)
    else:
        m = re.fullmatch(r'"[^"]+" "[^"]+[/\\]hook_post\.py" \w+ (\d+)(?: ([\w-]+))? \|\| true', cmd)
    return bool(m and (m[2] == TAG if m[2] else int(m[1]) == DEFAULT_PORT))


def _remove(data: dict, matches) -> int:
    removed = 0
    hooks = data.get("hooks", {})
    for event, groups in list(hooks.items()):
        if not isinstance(groups, list):
            continue
        kept = []
        for group in groups:
            items = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(items, list) and items:
                rest = [h for h in items if not matches(h)]
                removed += len(items) - len(rest)
                if not rest:
                    continue
                group["hooks"] = rest
            kept.append(group)
        if kept:
            hooks[event] = kept
        elif groups:
            hooks.pop(event)
    if not hooks:
        data.pop("hooks", None)
    return removed


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig").strip() or "{}")
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError(f"{path.name} 钩子格式无效")
    return data


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name(path.name + ".note4-backup")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        if path.exists():
            os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def install(port: int = DEFAULT_PORT, path: Path | None = None, *, legacy_path: Path | None = None) -> Path:
    # 测试和显式路径绝不触碰用户的全局设置。
    if path is None and legacy_path is None:
        legacy_path = legacy_settings_path()
    path = path or settings_path()
    data = _load(path)
    old = _load(legacy_path) if legacy_path is not None else {}
    _remove(data, _ours)
    hooks = data.setdefault("hooks", {})
    for event in EVENTS:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"{event} 钩子格式无效")
        handler = {"type": "command", "command": hook_command(event, port), "timeout": 3,
                   "async": event != "SessionEnd"}
        if os.name == "nt":
            handler["commandWindows"] = handler["command"]
        groups.append({"hooks": [handler]})
    if data != _load(path):
        _save(path, data)
    if legacy_path is not None and _remove(old, _legacy):
        _save(legacy_path, old)
    return path


def uninstall(path: Path | None = None) -> int:
    path = path or settings_path()
    data = _load(path)
    n = _remove(data, _ours)
    if n:
        _save(path, data)
    return n


def installed(path: Path | None = None) -> list[str]:
    hooks = _load(path or settings_path()).get("hooks", {})
    return [e for e, groups in hooks.items() if isinstance(groups, list) and
            any(_ours(h) for g in groups if isinstance(g, dict) for h in g.get("hooks", []) or [])]


def main() -> int:
    ap = argparse.ArgumentParser(description="NOTE4 的 Codex 会话监控")
    ap.add_argument("action", choices=("install", "uninstall", "status"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("FRIDGE_PORT", str(DEFAULT_PORT))))
    args = ap.parse_args()
    try:
        if args.action == "install":
            path = install(args.port)
            print(f"已配置 {len(EVENTS)} 个 Codex 钩子，端口 {args.port}，文件 {path}")
            print("请在 Codex CLI 输入 /hooks，核对并信任 NOTE4 的 hook_post.py 命令，然后重新打开会话。")
        elif args.action == "uninstall":
            print(f"已去掉 {uninstall()} 条 NOTE4 钩子")
        else:
            print("已配置 " + ", ".join(installed()))
    except (ValueError, OSError) as exc:
        print(f"钩子配置失败，{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
