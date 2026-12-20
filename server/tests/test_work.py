"""工作版：profile、工作计划页、首页、提示词、USB 配对、Claude Code 钩子安装、安装包里带的固件。"""

import json
import re
from datetime import date, datetime, timedelta

import pytest

from app import (assistant, claude_watch, clock, db, hooks_setup, netinfo, ota, pages, pairing, render, screens,
                 todos)
from tests.test_ota import fake_bin


@pytest.fixture
def work(monkeypatch):
    monkeypatch.setenv("FRIDGE_PROFILE", "work")
    db.apply_profile_env()
    yield


def _at(monkeypatch, d: date, hm: str) -> datetime:
    h, m = map(int, hm.split(":"))
    now = datetime(d.year, d.month, d.day, h, m, tzinfo=clock.tz())
    monkeypatch.setattr(clock, "now", lambda: now)
    monkeypatch.setattr(clock, "today", lambda: now.date())
    monkeypatch.setattr(db, "now_iso", lambda: now.replace(tzinfo=None).isoformat(timespec="seconds"))
    return now


# ---------------------------------------------------------------- profile

def test_profile_is_always_work(monkeypatch):
    monkeypatch.delenv("FRIDGE_PROFILE", raising=False)
    assert db.profile() == "work"  # 不经过 run_server.py 直接起后端也是 work
    db.set_setting("profile", "home")
    assert db.profile() == "work"
    assert db.get_setting("pages") == "home,claude,plan,todos,memos"  # 只有提醒、备忘、Claude Code 这几页


def test_work_profile_from_env_is_remembered(work, monkeypatch):
    assert db.profile() == "work"
    assert pages.enabled_pages() == ["home", "claude", "plan", "todos", "memos"]
    monkeypatch.delenv("FRIDGE_PROFILE")
    db.apply_profile_env()  # 没有环境变量时不改
    assert db.profile() == "work"
    db.set_setting("pages", "home,todos")
    assert pages.enabled_pages() == ["home", "todos"]  # 用户改过的照用


def test_work_mdns_name_is_random_and_stays_the_same(work, monkeypatch):
    """双系统：名字存在共用的数据库里，和电脑名无关，Windows 和 Ubuntu 广播的是同一个。"""
    monkeypatch.setattr(netinfo.socket, "gethostname", lambda: "DESKTOP-AB12 Work")
    name = netinfo.mdns_host()
    assert re.fullmatch(r"note4m-[0-9a-f]{6}", name)
    monkeypatch.setattr(netinfo.socket, "gethostname", lambda: "ubuntu-laptop")
    assert netinfo.mdns_host() == name == db.get_setting("mdns_name")
    db.set_setting("mdns_name", "My.Box")
    assert netinfo.mdns_host() == "mybox"


def test_mdns_name_never_collides_with_the_home_edition(monkeypatch):
    monkeypatch.delenv("FRIDGE_PROFILE", raising=False)
    assert netinfo.mdns_host().startswith("note4m-")  # 家用版是 note4-fridge


# ---------------------------------------------------------------- 工作计划

def test_agenda_expands_repeats_and_keeps_overdue(monkeypatch):
    day = date(2026, 12, 1)  # 周二
    _at(monkeypatch, day, "08:00")
    todos.add("站会", day.isoformat(), "09:30", remind=True, repeat="workdays")
    todos.add("写周报", day.isoformat())
    todos.add("回复审稿意见", (day - timedelta(days=2)).isoformat())
    todos.add("组会", (day + timedelta(days=2)).isoformat(), "14:00", remind=True)
    todos.add("以后的事", (day + timedelta(days=30)).isoformat())
    a = todos.agenda(day, 7)
    assert [e.todo.title for e in a[day]] == ["回复审稿意见", "站会", "写周报"]
    assert a[day][0].overdue
    standups = [d for d, es in a.items() if any(e.todo.title == "站会" for e in es)]
    assert standups == [date(2026, 12, d) for d in (1, 2, 3, 4, 7)]  # 工作日，跳过周末
    assert [e.todo.title for e in a[day + timedelta(days=2)]] == ["站会", "组会"]
    assert all(e.todo.title != "以后的事" for es in a.values() for e in es)


def test_agenda_keeps_todays_earlier_repeat_after_it_rolled(monkeypatch):
    day = date(2026, 12, 1)
    _at(monkeypatch, day, "08:00")
    tid = todos.add("站会", day.isoformat(), "09:30", remind=True, repeat="workdays")
    _at(monkeypatch, day, "11:00")  # 过了 60 分钟没确认：自动推到明天
    todos.roll_repeating()
    assert todos.get(tid).due_date == "2026-12-02"
    today = todos.agenda(day, 7)[day]
    assert [(e.todo.title, e.day, e.done) for e in today] == [("站会", day, False)]
    todos.complete(tid)  # 说“站会开完了”：算今天那次
    today = todos.agenda(day, 7)[day]
    assert today[0].done


def test_plan_and_work_home_render(work, monkeypatch):
    day = date(2026, 12, 1)
    now = _at(monkeypatch, day, "10:30")
    todos.add("站会", day.isoformat(), "09:30", repeat="daily")
    todos.add("和导师开会", day.isoformat(), "14:00", remind=True)
    todos.add("交周报", (day + timedelta(days=1)).isoformat(), "17:00")
    claude_watch.handle({"session_id": "s1", "cwd": "/home/me/paper"}, "UserPromptSubmit")
    st = render.DeviceStatus(battery=80)
    img = screens.render_plan(todos.agenda(day, 7), now, st)
    assert img.size == (render.W, render.H)
    names = [s.page for s in pages.screen_list()]
    assert names[:3] == ["home", "claude", "plan"]
    r = pages.render_screen(names.index("plan"), st)
    assert r.page == "plan"
    home = pages.render_screen(0, st)
    assert home.clock_rect is not None
    assert claude_watch.summary().working == 1
    assert screens.claude_line(claude_watch.summary()) is None  # 在干活的只在右上角显示个数
    claude_watch.handle({"session_id": "s1", "message": "要你批准"}, "Notification")
    line = screens.claude_line(claude_watch.summary())
    assert line and line[1] and "paper 在等你确认" == line[0]
    img = screens.render_home(now, todos.today_items(day), st, claude_watch.summary())
    assert img.size == (render.W, render.H)
    empty = screens.render_home(now, [], st, None)
    assert empty.size == (render.W, render.H)


# ---------------------------------------------------------------- 提示词

def test_prompt_only_covers_reminders_memos_and_claude(work):
    p = assistant.system_prompt()
    assert "工作提醒" in p and "备忘录（memos）" in p and "Claude Code 的情况" in p
    for gone in ("冰箱", "天气地点", "倒计时", "escalate", "claude_task", "朗读"):
        assert gone not in p.replace("不朗读", "")
    fields = set(assistant.AssistantResult.model_fields)
    assert fields == {"todos", "memos", "show", "reply"}
    claude_watch.handle({"session_id": "s1", "cwd": "/home/me/paper"}, "UserPromptSubmit")
    ctx = assistant.build_context("Claude 做完了吗")
    assert "paper（在干活）" in ctx and "冰箱" not in ctx and "天气" not in ctx


# ---------------------------------------------------------------- Claude Code 钩子安装

def test_hooks_install_keeps_other_settings_and_is_idempotent(tmp_path):
    path = tmp_path / "settings.json"
    other = {"type": "command", "command": "echo other"}
    path.write_text(json.dumps({"model": "opus", "hooks": {"Stop": [{"hooks": [other]}],
                                                           "PreToolUse": [{"matcher": "Bash", "hooks": [other]}]}}),
                    encoding="utf-8")
    hooks_setup.install(8780, path)
    hooks_setup.install(8790, path)  # 再装一次：换端口，不重复
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == "opus"
    assert data["hooks"]["PreToolUse"] == [{"matcher": "Bash", "hooks": [other]}]
    stop = [h for g in data["hooks"]["Stop"] for h in g["hooks"]]
    assert other in stop and len(stop) == 2
    ours = [h for h in stop if h != other][0]
    assert ours["async"] is True and "8790" in ours["command"] and "Stop" in ours["command"]
    assert set(hooks_setup.installed(path)) == set(hooks_setup.EVENTS)
    assert (tmp_path / "settings.json.note4-backup").exists()
    assert hooks_setup.uninstall(path) == len(hooks_setup.EVENTS)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["hooks"] == {"Stop": [{"hooks": [other]}], "PreToolUse": [{"matcher": "Bash", "hooks": [other]}]}


def test_hooks_install_refuses_broken_json(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ValueError):
        hooks_setup.install(8780, path)
    assert path.read_text(encoding="utf-8") == "{ not json"


def test_hook_command_without_curl_uses_python_script():
    cmd = hooks_setup.hook_command("Stop", 8780, curl="", python="/home/u/w/.venv/bin/python")
    assert cmd.startswith('"/home/u/w/.venv/bin/python" "') and "hook_post.py\" Stop 8780 note4-mobile || true" in cmd
    assert "app=note4-mobile" in hooks_setup.hook_command("Stop", 8780, curl="/usr/bin/curl")


def test_hooks_of_the_home_edition_are_left_alone(tmp_path):
    """同一台电脑上还装着墨水屏助手（端口 8780，钩子也 POST 到 /api/claude/hook）：装、卸这边都不能动它的。
    第一版（没带标记、端口 8781）写的钩子升级时换掉，不重复。"""
    home_curl = {"type": "command", "async": True, "timeout": 5, "command":
                 'curl -s -m 3 -o /dev/null -H "Content-Type: application/json" --data-binary @- '
                 '"http://127.0.0.1:8780/api/claude/hook?event=Stop" || true'}
    home_py = {"type": "command", "command": '"C:/p/python.exe" "C:/fridge/server/hook_post.py" Stop 8780 || true'}
    legacy = {"type": "command", "command": 'curl -s -m 3 -o /dev/null -H "Content-Type: application/json" '
              '--data-binary @- "http://127.0.0.1:8781/api/claude/hook?event=Stop" || true'}
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [home_curl, home_py]}, {"hooks": [legacy]}]}}),
                    encoding="utf-8")
    hooks_setup.install(8781, path)
    stop = [h for g in json.loads(path.read_text(encoding="utf-8"))["hooks"]["Stop"] for h in g["hooks"]]
    assert home_curl in stop and home_py in stop and legacy not in stop
    assert sum("note4-mobile" in h["command"] for h in stop) == 1
    assert hooks_setup.uninstall(path) == len(hooks_setup.EVENTS)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["hooks"] == {"Stop": [{"hooks": [home_curl, home_py]}]}


# ---------------------------------------------------------------- USB 配对

class FakeDevice:
    """假的设备串口：收到 NOTE4 命令就按固件的格式回答，前面混着日志。"""

    def __init__(self, paired=False, wifi=(), reject=None):
        self.out = b""
        self.paired = paired
        self.wifi = list(wifi)
        self.reject = reject
        self.received: list[str] = []

    def reset_input_buffer(self):
        self.out = b""

    def write(self, data: bytes):
        for line in data.decode().splitlines():
            if not line.startswith("NOTE4 "):
                continue
            self.received.append(line)
            cmd = line[6:]
            if cmd == "HELLO":
                info = {"id": "note4-abcdef", "fw": "20261201.232038", "paired": self.paired, "name": "",
                        "host": "", "wifi": self.wifi}
                self.out += b"I (123) net: retrying\r\n\nNOTE4 INFO " + json.dumps(info).encode() + b"\n"
            elif cmd.startswith("PAIR "):
                self.out += (f"\nNOTE4 ERROR {self.reject}\n" if self.reject else "\nNOTE4 PAIRED\n").encode()
            elif cmd == "UNPAIR":
                self.out += b"\nNOTE4 UNPAIRED\n"

    def read(self, n):
        data, self.out = self.out[:n], self.out[n:]
        return data

    def close(self):
        pass


@pytest.fixture
def fake_usb(monkeypatch):
    dev = FakeDevice(wifi=["Home-2G"])
    monkeypatch.setattr(pairing, "_open", lambda port: dev)
    monkeypatch.setattr(pairing, "list_ports", lambda: [("COM9", "USB 串行设备")])
    monkeypatch.setattr(pairing.time, "sleep", lambda s: None)
    monkeypatch.setattr(netinfo, "public_host", lambda: "192.168.1.23")
    return dev


def test_pair_writes_token_address_and_wifi(work, fake_usb):
    info = pairing.pair("COM9", [("Office", "secret-pass")], 8780)
    assert info["id"] == "note4-abcdef"
    sent = json.loads(fake_usb.received[-1][len("NOTE4 PAIR "):])
    assert sent["token"] == db.get_setting("device_token")
    assert sent["host"] == "192.168.1.23" and sent["port"] == 8780
    assert sent["mdns"] == netinfo.mdns_host() and sent["mdns"].startswith("note4m-")
    assert sent["wifi"] == [{"ssid": "Office", "pass": "secret-pass"}]
    ev = db.recent_events(5)[0]
    assert "note4-abcdef" in ev["reply"] and "secret-pass" not in json.dumps(ev, ensure_ascii=False)


def test_pair_error_is_explained(fake_usb):
    fake_usb.reject = "bad_wifi"
    with pytest.raises(pairing.PairError, match="Wi-Fi"):
        pairing.pair("COM9", [("x", "short")], 8780)


def test_pair_page_is_local_only(client, fake_usb):
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app, client=("192.168.1.50", 40000), base_url="http://192.168.1.10:8781") as lan:
        assert lan.get("/pair", params={"t": db.ensure_web_token()}, follow_redirects=True).status_code == 403
    r = client.get("/pair")
    assert r.status_code == 200 and "note4-abcdef" in r.text and "COM9" in r.text


def test_pair_page_flow(client, fake_usb, monkeypatch):
    monkeypatch.setattr(pairing, "saved_wifi_password", lambda ssid: None)
    r = client.post("/pair", data={"port": "COM9", "ssid": "Unknown-Net", "password": ""}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]  # 没密码、设备也没连过
    r = client.post("/pair", data={"port": "COM9", "ssid": "Home-2G", "password": ""}, follow_redirects=False)
    assert r.status_code == 303 and "just=note4-abcdef" in r.headers["location"]  # 设备记得这个 Wi-Fi：不发密码
    assert json.loads(fake_usb.received[-1][len("NOTE4 PAIR "):])["wifi"] == []
    page = client.get(r.headers["location"])
    assert "等 note4-abcdef 连上" in page.text and 'http-equiv="refresh"' in page.text


# ---------------------------------------------------------------- 安装包里带的固件

def test_bundled_firmware_is_published_once(monkeypatch, tmp_path):
    monkeypatch.setattr(ota, "BUNDLE_DIR", tmp_path / "bundle")
    assert ota.publish_bundled() is None
    (tmp_path / "bundle").mkdir()
    (tmp_path / "bundle" / "a.bin").write_bytes(fake_bin("20261201.120000"))
    (tmp_path / "bundle" / "junk.bin").write_bytes(b"nope")
    img = ota.publish_bundled()
    assert img and img.version == "20261201.120000"
    assert ota.publish_bundled() is None  # 已经推送过同一版
    ota.publish(fake_bin("20261202.090000"))  # 控制台推了更新的：不退回去
    assert ota.publish_bundled() is None
    assert db.get_setting("ota_version") == "20261202.090000"


def test_font_lookup_finds_fonts_in_subfolders(monkeypatch, tmp_path):
    sub = tmp_path / "opentype" / "noto"
    sub.mkdir(parents=True)
    (sub / "NotoSansCJK-Regular.ttc").write_bytes(b"x")
    monkeypatch.setattr(render, "FONT_DIRS", [tmp_path])
    render._find_font_file.cache_clear()
    try:
        assert render._find_font_file("NotoSansCJK-Regular.ttc") == sub / "NotoSansCJK-Regular.ttc"
        assert render._find_font_file("msyh.ttc") is None
    finally:
        render._find_font_file.cache_clear()
