"""Codex 命令钩子、协议、状态页与旧配置兼容性。"""

import io
import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from PIL import Image
import pytest

import hook_post
from app import codex_screen, codex_watch as watch, db, hooks_setup, pages


def test_turns_and_interrupt(client):
    def emit(name, tid, **kw):
        data = {"session_id": "monitor-turns", "hook_event_name": name, "turn_id": tid,
                "cwd": "/work/Product", **kw}
        assert client.post("/api/codex/hook", json=data).status_code == 204

    emit("UserPromptSubmit", "first")
    emit("PreToolUse", "first")
    emit("PermissionRequest", "first", tool_input={"command": "private"})
    assert watch.summary().waiting == 1
    emit("Interrupt", "first")
    emit("Stop", "first")
    emit("PostToolUse", "first")
    assert watch.summary().mood == watch.INTERRUPTED
    assert watch.check() is None
    emit("UserPromptSubmit", "second")
    emit("Stop", "first")
    emit("Interrupt", "first")
    emit("Stop", "second", agent_id="child")
    assert watch.summary().working == 1
    emit("Stop", "second", last_assistant_message="private")
    emit("PreToolUse", "second")
    assert watch.summary().done == 1
    assert "private" not in watch.debug_dump()
    emit("SessionEnd", "")
    emit("PostToolUse", "second")
    assert not watch.sessions()
    emit("SessionStart", "")
    assert watch.summary().mood == watch.IDLE


def test_old_page_order_and_notices(client):
    db.set_setting("pages", "todos,claude,home,codex")
    assert pages.enabled_pages() == ["todos", "codex", "home"]
    db.set_setting("pages", "home,todos")
    assert pages.enabled_pages() == ["home", "todos"]
    with db.connect() as conn:
        conn.execute("INSERT INTO notices VALUES ('cc-legacy','claude','old','old',9999999999,0)")
    assert watch.get_notice("cc-legacy") is None and watch.pending_notice() is None
    assert client.post("/api/claude/hook", json={"session_id": "old"}).status_code == 404


def test_status_card_and_browser_rejection(client):
    body = {"session_id": "card", "hook_event_name": "UserPromptSubmit", "cwd": "/work/Notes"}
    for headers in ({"origin": "https://example.invalid"}, {"sec-fetch-site": "same-origin"},
                    {"x-forwarded-for": "127.0.0.1"}):
        assert client.post("/api/codex/hook", json=body, headers=headers).status_code in (401, 403)
    assert not watch.sessions()
    assert client.post("/api/codex/hook", json=body).status_code == 204
    page = client.get("/preview/codex-status").text
    assert "Codex 会话" in page and "Notes" in page and "执行中" in page
    assert client.get("/preview/codex.gif?mood=unknown").status_code == 404
    for mood in codex_screen.MOOD_TEXT:
        gif = client.get("/preview/codex.gif", params={"mood": mood})
        assert gif.headers["content-type"] == "image/gif"
        im = Image.open(io.BytesIO(gif.content))
        frames = codex_screen.sprite_frames(mood)
        assert im.n_frames == len(frames)
        assert len({f.tobytes() for f in frames}) == len(frames)
        for index, frame in enumerate(frames):
            im.seek(index)
            assert im.convert("1").tobytes() == frame.tobytes()


def test_install_migrates_only_owned_legacy_hooks(tmp_path, monkeypatch):
    manager = hooks_setup
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "custom"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "old"))
    legacy = manager.legacy_settings_path()
    legacy.parent.mkdir()
    def original(port):
        return {"type": "command", "command": 'curl -s --data-binary @- '
                f'"http://127.0.0.1:{port}/api/claude/hook?event=Stop" || true'}
    other = {"type": "command", "command": "python ~/note4-mobile/foo.py"}
    keep = original(8799)
    legacy.write_text(json.dumps({"keep": "yes", "hooks": {"Stop": [
        {"hooks": [original(manager.DEFAULT_PORT), other, keep]}]}}), encoding="utf-8")
    installed = manager.install()
    assert installed == tmp_path / "custom/hooks.json"
    assert json.loads(legacy.read_text(encoding="utf-8")) == {
        "keep": "yes", "hooks": {"Stop": [{"hooks": [other, keep]}]}}
    before = installed.read_bytes()
    manager.install()
    assert before == installed.read_bytes()
    headers = json.loads(before)["hooks"]
    assert set(headers) == set(hook_post.EVENTS)
    for event, groups in headers.items():
        h = groups[0]["hooks"][0]
        assert h["timeout"] <= 3 and h["async"] == (event != "SessionEnd")
    assert manager.uninstall() == len(hook_post.EVENTS)


def test_real_command_is_quiet_and_sends_only_metadata(tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    shell = (shutil.which("pwsh") or shutil.which("powershell")) if os.name == "nt" else "/bin/sh"
    if not shell:
        pytest.skip("需要系统命令解释器")
    with HTTPServer(("127.0.0.1", 0), Handler) as receiver:
        server = threading.Thread(target=receiver.serve_forever, daemon=True)
        server.start()
        cmd = hooks_setup.hook_command("Stop", receiver.server_port)
        args = ([shell, "-NoProfile", "-NonInteractive", "-Command", cmd] if os.name == "nt"
                else [shell, "-c", cmd])
        data = json.dumps({"session_id": "test", "turn_id": "turn", "cwd": "/users/Secret/墨水屏/server",
                           "hook_event_name": "Stop", "prompt": "secret", "last_assistant_message": "secret",
                           "tool_input": {"command": "secret"}, "transcript_path": "secret"},
                          ensure_ascii=False).encode()
        try:
            run = subprocess.run(args, input=data, cwd=tmp_path, capture_output=True, timeout=8)
            assert run.returncode == 0 and not run.stdout and not run.stderr
        finally:
            receiver.shutdown()
            server.join()
    assert received == [("/api/codex/hook", {"session_id": "test", "turn_id": "turn",
                                             "hook_event_name": "Stop", "project": "墨水屏/server"})]
    offline = subprocess.run(args, input=data, cwd=tmp_path, capture_output=True, timeout=8)
    assert offline.returncode == 0 and not offline.stdout and not offline.stderr
