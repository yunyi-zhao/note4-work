"""Claude Code 会话监视：钩子事件 → 状态 → 提醒 → 设备。"""
import time

from fastapi.testclient import TestClient

from app import claude_screen, claude_watch, db
from app.claude_watch import DONE, IDLE, WAITING, WORKING


def _hook(client, event, sid="s1", cwd=r"C:\Users\me\Desktop\My Projects\墨水屏\fridge\server", **extra):
    r = client.post(f"/api/claude/hook?event={event}",
                    json={"session_id": sid, "cwd": cwd, "hook_event_name": event, **extra})
    assert r.status_code == 204 and r.content == b""  # 空内容：不能被当成上下文塞给 Claude
    return r


def _state(sid="s1"):
    return {s.id: s for s in claude_watch.sessions(include_hidden=True)}.get(sid)


def test_hook_events_drive_session_state(client):
    _hook(client, "SessionStart")
    s = _state()
    assert s.state == IDLE and s.project == "fridge/server"
    _hook(client, "UserPromptSubmit", prompt="不会被保存")
    assert _state().state == WORKING
    _hook(client, "Notification", message="Claude needs your permission to use Bash")
    assert _state().state == WAITING and "permission" in _state().message
    _hook(client, "PostToolUse", tool_name="Bash")
    assert _state().state == WORKING
    _hook(client, "Stop")
    assert _state().state == DONE
    _hook(client, "Notification", message="Claude is waiting for your input")  # 做完后的空闲提示
    assert _state().state == DONE
    assert "不会被保存" not in claude_watch.debug_dump()
    _hook(client, "SessionEnd")
    assert _state() is None


def test_late_tool_event_after_stop_is_ignored(client):
    _hook(client, "UserPromptSubmit", sid="late")
    _hook(client, "Stop", sid="late")
    _hook(client, "PostToolUse", sid="late")  # 异步钩子：上一轮最后一次工具调用的事件晚到了
    assert _state("late").state == DONE
    with db.connect() as conn:  # 过了一会儿才来的工具事件：说明真的开始了新一轮（比如漏了提交事件）
        conn.execute("UPDATE claude_sessions SET state_since = ? WHERE id = 'late'", (time.time() - 30,))
    _hook(client, "PostToolUse", sid="late")
    assert _state("late").state == WORKING


def test_hook_rejects_lan_clients():
    from app.main import app
    with TestClient(app, client=("192.168.1.50", 50000), base_url="http://192.168.1.10:8781") as lan:
        r = lan.post("/api/claude/hook", json={"session_id": "x", "hook_event_name": "Stop"})
        assert r.status_code in (401, 403)
    assert _state("x") is None


def test_waiting_and_all_done_notices(client):
    _hook(client, "UserPromptSubmit", sid="a", cwd=r"C:\p\alpha")
    _hook(client, "UserPromptSubmit", sid="b", cwd=r"C:\p\beta")
    _hook(client, "Notification", sid="a", cwd=r"C:\p\alpha", message="needs permission")
    now = time.time()
    assert claude_watch.check(now + 5) is None           # 人可能就在电脑前，先不打扰
    assert claude_watch.check(now + 30) == "alpha 在等你确认。"
    assert claude_watch.check(now + 60) is None          # 同一次等待只提醒一次
    assert claude_watch.pending_notice()["text"] == "alpha 在等你确认。"

    _hook(client, "PostToolUse", sid="a", cwd=r"C:\p\alpha")
    with db.connect() as conn:  # 假装这一轮干了两分钟
        conn.execute("UPDATE claude_sessions SET turn_started = ?", (time.time() - 120,))
    _hook(client, "Stop", sid="a", cwd=r"C:\p\alpha")
    assert claude_watch.check(time.time() + 20) is None   # beta 还在干活
    _hook(client, "Stop", sid="b", cwd=r"C:\p\beta")
    assert claude_watch.check(time.time() + 2) is None    # 刚停，等一下看会不会马上开始下一轮
    assert claude_watch.check(time.time() + 20) == "所有 Claude Code 会话都做完了。"
    assert claude_watch.check(time.time() + 40) is None


def test_done_is_said_once_not_for_rounds_the_session_started_itself(client):
    """会话自己醒过来干的一轮（后台任务做完、/loop 定时唤醒）做完了不报；你再发消息，做完了才再报。"""
    cwd = r"C:\Users\me\Desktop\My Projects"

    def finish_long_round():
        _hook(client, "Stop", sid="e", cwd=cwd)
        db.cache_put("claude_done_notice", 0, "{}")  # 只看这一轮该不该报，不受上一次提醒时间影响
        with db.connect() as conn:  # 假装这一轮干了 5 分钟
            conn.execute("UPDATE claude_sessions SET turn_started = ? WHERE id = 'e'", (time.time() - 300,))
        return claude_watch.check(time.time() + 20)

    _hook(client, "UserPromptSubmit", sid="e", cwd=cwd, prompt="continue")
    assert finish_long_round() == "My Projects 做完了。"

    _hook(client, "UserPromptSubmit", sid="e", cwd=cwd,
          prompt="<task-notification>\n<task-id>b1npo81zz</task-id>\n<status>completed</status>")
    assert _state("e").state == WORKING
    assert finish_long_round() is None                      # 后台任务做完把它叫醒的

    with db.connect() as conn:  # 过了一阵才有工具事件、前面没有提交事件：定时唤醒自己开始的
        conn.execute("UPDATE claude_sessions SET state_since = ? WHERE id = 'e'", (time.time() - 60,))
    _hook(client, "PostToolUse", sid="e", cwd=cwd)
    assert _state("e").state == WORKING
    assert finish_long_round() is None

    _hook(client, "UserPromptSubmit", sid="e", cwd=cwd, prompt="<<autonomous-loop-dynamic>>")
    assert finish_long_round() is None

    _hook(client, "UserPromptSubmit", sid="e", cwd=cwd, prompt="再把测试补上")
    _hook(client, "Notification", sid="e", cwd=cwd, message="needs permission")
    _hook(client, "PostToolUse", sid="e", cwd=cwd)          # 批准了权限：还是你发的这一轮
    assert finish_long_round() == "My Projects 做完了。"


def test_prompt_from_user():
    assert claude_watch.prompt_from_user("帮我修一下登录页")
    assert claude_watch.prompt_from_user(None)              # 没带提示词：当成人打的
    assert not claude_watch.prompt_from_user("<task-notification><task-id>x</task-id>")
    assert not claude_watch.prompt_from_user("  <scheduled-task>daily</scheduled-task>")
    assert not claude_watch.prompt_from_user("This session is being continued from a previous conversation …")


def test_short_turns_do_not_notify(client):
    _hook(client, "UserPromptSubmit", sid="c")
    _hook(client, "Stop", sid="c")
    assert claude_watch.check(time.time() + 30) is None


def test_device_gets_claude_page_and_notice(client, device_headers, monkeypatch):
    _hook(client, "UserPromptSubmit", sid="d")
    cfg = client.get("/api/device/config", headers=device_headers).json()
    assert cfg["poll_seconds"] == 15  # 有会话在干活：同步加快
    r = client.get("/api/device/frame?screen=1", headers=device_headers)
    assert r.headers["x-page"] == "claude" and r.headers["x-sticky"] == "1"
    x, y, w, h, n, ms = map(int, r.headers["x-anim"].split(","))
    assert x % 8 == 0 and w % 8 == 0 and n == 3
    a = client.get("/api/device/anim?screen=1", headers=device_headers)
    assert len(a.content) == n * w * h // 8 and a.headers["x-anim-hash"] == r.headers["x-anim-hash"]
    assert client.get("/api/device/anim?screen=0", headers=device_headers).status_code == 404

    _hook(client, "Notification", sid="d", message="needs permission")
    claude_watch.check(time.time() + 30)
    nid = client.get("/api/device/config", headers=device_headers).json()["result"]
    assert nid.startswith("cc-")
    st = client.get(f"/api/device/task/{nid}", headers=device_headers).json()
    # 办公室用：只亮屏显示 Claude 页，不给任何音频（以前的“叮咚”地址也没了）
    assert st["status"] == "done" and st["screen"] == 1 and st["audio"] is None
    assert client.get(f"/api/device/task/{nid}/audio", headers=device_headers).status_code == 404
    assert client.get("/api/device/frame?view=voice", headers=device_headers).status_code == 200
    assert client.get("/api/device/config", headers=device_headers).json()["result"] is None


def test_sprites_render_for_every_mood():
    for mood in (WORKING, WAITING, DONE, IDLE, "none"):
        frames = claude_screen.sprite_frames(mood)
        assert frames and all(f.size == claude_screen.SPRITE_RECT[2:] for f in frames)
        spec = claude_screen.anim_spec(mood)
        assert (spec is None) == (len(frames) == 1)
    assert claude_watch.project_label(r"C:\dev\note4\fridge-firmware") == "fridge-firmware"
