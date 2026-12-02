"""在设备上用语音开一个新的 Claude Code 会话，例如“去 My Projects 里的 cv-studio 项目把上传按钮修一下”。

AI（assistant.py）能看到项目文件夹列表，由它挑出项目名、整理好任务（AssistantResult.claude_task）；
这个模块负责校验和启动：
- 项目只能是“项目文件夹”下面的一级文件夹。项目文件夹默认是这个仓库所在的文件夹（My Projects），
  可以在设置页改。名字必须在列表里，新建项目时必须是合法的文件夹名；不接受路径，防止跑到别处去。
- 在一个新的终端窗口里启动交互式的 claude，不用 -p 无头模式。权限模式、Remote Control 这些都和你平时
  自己开的一样：要确认时可以在窗口里点，开了 Remote Control 的话也能在手机上接着管。
- 用 CreateProcess 直接启动 claude.exe，参数按列表传，中间不经过 cmd.exe 或 PowerShell。语音转写出来的
  文字里就算有 & | " 这类字符，也不会被当成命令执行。
- Linux（工作版装在 Ubuntu 上时）：用 gnome-terminal / ptyxis / konsole / xfce4-terminal / xterm 开窗口，
  同样按参数列表传给 claude，不经过 shell。后端是 systemd 用户服务启动的，缺图形界面的环境变量时从
  `systemctl --user show-environment` 补上。
- 工作版没有默认的项目文件夹（不知道你的项目放在哪），要先在设置页填。
- 开出来的会话照常被 claude_watch 的钩子记录：设备的 Claude 页能看到它在干活，做完了会提醒。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field

from . import db

log = logging.getLogger("fridge.claude")

MAX_PROJECTS = 150
MAX_TASK = 1000
DEDUPE_S = 60  # 同一个任务这么短时间内又来一次（比如设备重发），不再开第二个窗口
_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
# 后端如果是在某个 Claude Code 会话里启动的（比如调试时），这些会话专属的环境变量不能传给新会话：
# 带着 CLAUDECODE，claude 会以为自己嵌套在别的会话里。用户自己设的 CLAUDE_CODE_* 配置不动。
_SESSION_ENV = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
                "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_SESSION_ATTENDED",
                "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_BRIDGE_SESSION_ID",
                "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_SSE_PORT")

_recent: dict[tuple[str, str], float] = {}
_lock = threading.Lock()


class ClaudeTaskOp(BaseModel):
    project: str = Field(description="项目文件夹名：照抄上下文“项目文件夹”列表里的一个；新建项目时写新文件夹名")
    task: str = Field(description="交给 Claude Code 的完整任务：一段中文，保留用户说的所有细节，不要自己加要求")
    create: bool = Field(default=False, description="用户明确说要新建一个项目时才为 true")


@dataclass
class Launch:
    ok: bool
    message: str      # 成功时是“项目：任务”，失败时是可以直接朗读的原因
    project: str = ""
    path: str = ""


def enabled() -> bool:
    return db.get_setting("claude_launch_enabled") != "0"


def projects_dir() -> Path | None:
    custom = (db.get_setting("claude_projects_dir") or "").strip()
    if custom:
        return Path(custom).expanduser()
    if db.profile() == "work":
        return None  # 工作版装在别的电脑上，不知道项目在哪：要在设置页填
    return db.SERVER_DIR.parents[2]  # fridge/server → 墨水屏 → My Projects


def projects() -> list[str]:
    root = projects_dir()
    if root is None:
        return []
    try:
        names = [p.name for p in root.iterdir()
                 if p.is_dir() and not p.name.startswith((".", "$", "~"))]
    except OSError:
        return []
    return sorted(names, key=str.casefold)[:MAX_PROJECTS]


def _norm(s: str) -> str:
    return re.sub(r"[\s\-_.·・]+", "", s).casefold()


def resolve(name: str) -> str | None:
    """AI 给的项目名 → 真实文件夹名。先精确匹配，再忽略大小写、空格和 - _ . 匹配（“cv studio” → cv-studio）。"""
    names = projects()
    if name in names:
        return name
    hits = [x for x in names if _norm(x) == _norm(name)]
    return hits[0] if len(hits) == 1 else None


def claude_exe() -> str | None:
    """找 claude.exe。只认 .exe：npm 装的 claude.cmd 会经过 cmd.exe，转写文字里的特殊字符可能被当成命令。
    Linux 上找 claude（原生安装在 ~/.local/bin，npm 装的是带 #! 的脚本，都能直接执行）。"""
    if os.name != "nt":
        for c in (shutil.which("claude"), str(Path.home() / ".local" / "bin" / "claude")):
            if c and Path(c).is_file() and os.access(c, os.X_OK):
                return c
        return None
    candidates = [shutil.which("claude.exe"), str(Path.home() / ".local" / "bin" / "claude.exe")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(str(Path(local) / "Microsoft" / "WinGet" / "Links" / "claude.exe"))
    for c in candidates:
        if c and c.lower().endswith(".exe") and Path(c).is_file():
            return c
    return None


def _valid_new_name(name: str) -> bool:
    return (0 < len(name) <= 60 and not _BAD_NAME.search(name) and name not in (".", "..")
            and not name.endswith((".", " ")) and name.split(".")[0].casefold() not in _RESERVED)


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _SESSION_ENV}
    if os.name != "nt" and not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        env.update(_session_env())
    return env


_GUI_ENV = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
            "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE")


def _session_env() -> dict[str, str]:
    """systemd 用户服务里没有图形界面的环境变量；桌面登录时会导进 systemd 用户管理器，从那里取。"""
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    env = {}
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k in _GUI_ENV and v:
            env[k] = v
    return env


# Linux 终端：程序名 → 放在命令前面的参数（后面直接接 claude 和它的参数，不经过 shell）
_TERMINALS = (("gnome-terminal", ["--"]), ("ptyxis", ["--new-window", "--"]), ("konsole", ["-e"]),
              ("xfce4-terminal", ["-x"]), ("kitty", []), ("alacritty", ["-e"]), ("xterm", ["-e"]))


def terminal_argv(args: list[str]) -> list[str] | None:
    """Linux：在新终端窗口里运行 args；找不到终端时 None。Windows 直接用 args（CREATE_NEW_CONSOLE）。"""
    if os.name == "nt":
        return args
    for name, prefix in _TERMINALS:
        path = shutil.which(name)
        if path:
            return [path, *prefix, *args]
    return None


def _note(transcript: str) -> str:
    said = f"用户的原话（语音识别结果）：“{transcript}”。" if transcript else ""
    where = "办公桌上" if db.profile() == "work" else "家里"
    return (f"这个会话是用户在{where}的墨水屏设备上用语音开的，用户这会儿多半不在电脑前。第一条消息是语音识别后由 AI 整理的任务，"
            "可能有同音错字，请结合项目内容理解；有拿不准的地方，按最合理的理解去做，最后说明你是怎么理解的、做了什么。" + said)


def launch(op: ClaudeTaskOp, transcript: str = "") -> Launch:
    if not enabled():
        return Launch(False, "开 Claude Code 的功能在设置里关掉了。")
    task = " ".join(op.task.split()).lstrip("-").strip()[:MAX_TASK]  # 开头是 - 会被当成命令行选项
    if not task:
        return Launch(False, "没听清要 Claude Code 做什么，再说一次吧。")
    if re.fullmatch(r"[A-Za-z][\w-]*", task):  # 单个英文词可能撞上 claude 的子命令（update、doctor…）
        return Launch(False, "要 Claude Code 做的事说得具体一点吧。")
    root = projects_dir()
    if root is None:
        return Launch(False, "还没设置项目文件夹：在这台电脑的网页设置里填上你的项目都放在哪个文件夹。")
    if op.create:
        name = op.project.strip()
        if not _valid_new_name(name):
            return Launch(False, f"“{op.project}”不能当文件夹名，换个名字吧。")
        name = resolve(name) or name  # 其实已经有了：直接用现有的
    else:
        found = resolve(op.project.strip())
        if found is None:
            return Launch(False, f"{root.name} 里没找到叫“{op.project}”的项目。")
        name = found
    path = root / name
    try:  # 再保险一次：最后的路径必须正好在项目文件夹下面一级
        if path.resolve().parent != root.resolve():
            return Launch(False, f"“{op.project}”不在项目文件夹里。")
    except OSError:
        return Launch(False, f"“{op.project}”这个路径不能用。")
    exe = claude_exe()
    if exe is None:
        return Launch(False, "这台电脑上没找到 claude，开不了 Claude Code。")
    args = terminal_argv([exe, "--name", f"语音任务：{task[:24]}", "--append-system-prompt", _note(transcript), task])
    if args is None:
        return Launch(False, "这台电脑上没找到能开窗口的终端程序，开不了 Claude Code。")

    now = time.time()
    key = (name.casefold(), task)
    with _lock:
        for k in [k for k, t in _recent.items() if now - t > DEDUPE_S]:
            del _recent[k]
        if key in _recent:
            return Launch(False, f"刚刚已经在 {name} 里开过这个任务了。", name, str(path))
        _recent[key] = now
    created = not path.exists()
    try:
        path.mkdir(exist_ok=True)  # 新建项目；已有的不受影响
        subprocess.Popen(args, cwd=str(path), env=_env(), close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    except OSError as exc:
        with _lock:
            _recent.pop(key, None)
        if created:  # 没开起来就别留下一个空文件夹
            try:
                path.rmdir()
            except OSError:
                pass
        log.warning("claude launch failed: %s", exc)
        return Launch(False, f"Claude Code 没启动起来：{exc}", name, str(path))
    db.log_event("claude", transcript or None, f"开了 Claude Code：{name} · {task}",
                 {"project": name, "task": task, "created": bool(op.create)})
    log.info("launched claude in %s: %s", path, task)
    return Launch(True, f"{name}：{task}", name, str(path))


def prompt_line(allowed: bool) -> str:
    """给 AI 的上下文：能开的话列出项目文件夹，不能开就说明原因。"""
    if not enabled():
        return "开 Claude Code：已在设置里关闭"
    if not allowed:
        return "开 Claude Code：这里不能用（只能在墨水屏上说，或者在这台电脑的网页上打字）"
    root = projects_dir()
    if root is None:
        return "开 Claude Code：还没在网页设置里填项目文件夹（用户要开的话，告诉他先去设置）"
    return f"项目文件夹（{root.name}，可以让 Claude Code 去里面干活）：{', '.join(projects()) or '（空）'}"
