from datetime import date, datetime, timedelta

import pytest

from app import alarms, assistant, claude_watch, clock, db, llm, memos, render, screens, todos
from app.assistant import AssistantResult
from app.memos import MemoOp
from app.todos import TodoOp


# ---------------------------------------------------------------- 时间

def test_posix_tz_and_lunar():
    assert clock.posix_tz("Europe/London") == "GMT0BST,M3.5.0/1,M10.5.0"
    assert clock.posix_tz("Asia/Shanghai") == "CST-8"
    assert clock.lunar_text(date(2026, 11, 29)) == "农历十月廿一"
    assert clock.lunar_text(date(2026, 2, 17)) == "农历正月初一"


def test_timezone_follows_computer_then_setting(monkeypatch):
    assert clock.tz_name() == "Europe/London"  # 认不出这台电脑的时区（conftest 里设的）
    monkeypatch.setattr(clock, "system_tz", lambda: "Asia/Tokyo")
    assert clock.tz_name() == "Asia/Tokyo"
    db.set_setting("timezone", "America/New_York")
    assert clock.tz_name() == "America/New_York"


# ---------------------------------------------------------------- 待办

def test_next_date_rules():
    fri = date(2026, 11, 27)
    assert todos.next_date(fri, "workdays") == date(2026, 11, 30)
    assert todos.next_date(date(2026, 1, 31), "monthly") == date(2026, 2, 28)
    assert todos.next_date(date(2028, 2, 29), "yearly") == date(2029, 2, 28)


def test_time_only_todo_goes_to_today_or_tomorrow(monkeypatch):
    _at(monkeypatch, clock.today(), "15:00")  # 别跨零点（00:03 的“5 分钟前”是昨天 23:58）
    now = clock.now()
    past = (now - timedelta(minutes=5)).strftime("%H:%M")
    t = todos.get(todos.add("测试", None, past, True))
    assert t.due_date == (now.date() + timedelta(days=1)).isoformat()


def test_repeating_completion_and_missed_rollover():
    today = clock.today()
    tid = todos.add("吃药", today.isoformat(), "08:00", True, "daily")
    assert "下次" in todos.complete(tid)
    assert todos.get(tid).due_date == (today + timedelta(days=1)).isoformat()
    # 一周前就错过的每日提醒，自动滚到今天或明天
    old = todos.add("喝水", (today - timedelta(days=7)).isoformat(), "00:00", True, "daily")
    todos.list_open()
    assert date.fromisoformat(todos.get(old).due_date) >= today


def test_todo_ops_add_complete_delete():
    r = todos.apply_ops([TodoOp(action="add", title="买牛奶"),
                         TodoOp(action="add", title="开会", due_date=clock.today().isoformat(), due_time="15:00",
                                remind=True)])
    assert len(r.changes) == 2
    r = todos.apply_ops([TodoOp(action="complete", title="买牛奶"), TodoOp(action="delete", title="不存在")])
    assert r.changes[0].startswith("✓ 买牛奶") and "不存在" in r.skipped[0]


# ---------------------------------------------------------------- 提醒

def test_alarm_schedule_and_ack_flow():
    ringing = clock.now() - timedelta(seconds=20)  # 正在响（过点 30 分钟内都还在列表里）
    tid = todos.add("打电话", ringing.date().isoformat(), ringing.strftime("%H:%M"), True)
    todos.add("不响铃", ringing.date().isoformat(), ringing.strftime("%H:%M"), False)
    ups = alarms.upcoming()
    assert [a.title for a in ups] == ["打电话"]
    a = ups[0]
    assert alarms.ack(a.id, "snooze") == "10 分钟后再提醒"
    ups2 = alarms.upcoming()
    assert ups2 and ups2[0].id != a.id and ups2[0].at > a.at  # 推迟后是新的提醒 id
    alarms.ack(ups2[0].id, "done")
    assert alarms.upcoming() == [] and todos.get(tid).done


def _at(monkeypatch, d: date, hm: str) -> None:
    h, m = (int(x) for x in hm.split(":"))
    monkeypatch.setattr(clock, "now", lambda: datetime(d.year, d.month, d.day, h, m, tzinfo=clock.tz()))


def test_daily_done_after_rollover_keeps_the_next_reminder(monkeypatch):
    """2026-11-29：每天 22:00 吃维生素，23:32 说“今天的吃过了”——那时已经自动推到 30 号，
    完成又把它推到 1 号，30 号晚上就没响。现在算 29 号那次，30 号照常响。"""
    d0 = clock.today()
    d1, d2 = d0 + timedelta(days=1), d0 + timedelta(days=2)
    tid = todos.add("吃维生素片", d0.isoformat(), "22:00", True, "daily")
    _at(monkeypatch, d0, "23:32")
    todos.list_open()  # 22:30 后自动推到明天
    assert todos.get(tid).due_date == d1.isoformat()
    assert "照常提醒" in todos.complete(tid)
    assert todos.get(tid).due_date == d1.isoformat()
    assert "已经记过" in todos.complete(tid)  # 再说一遍也不往后推
    assert todos.get(tid).due_date == d1.isoformat()
    _at(monkeypatch, d1, "22:00")
    assert [a.title for a in alarms.upcoming()] == ["吃维生素片"]
    # 第二天按时吃了：推到后天；同一天又说一遍不再推
    _at(monkeypatch, d1, "21:50")
    todos.complete(tid)
    assert todos.get(tid).due_date == d2.isoformat()
    todos.complete(tid)
    assert todos.get(tid).due_date == d2.isoformat()


def test_done_past_midnight_counts_for_last_night(monkeypatch):
    d0 = clock.today()
    d1 = d0 + timedelta(days=1)
    tid = todos.add("吃维生素片", d0.isoformat(), "22:00", True, "daily")
    _at(monkeypatch, d1, "00:30")  # 昨晚 22:00 那次没确认，已经推到今天
    todos.complete(tid)
    assert todos.get(tid).due_date == d1.isoformat()  # 今晚照常
    _at(monkeypatch, d1, "20:00")  # 今晚提前吃了：离今晚那次近，算今晚的
    todos.complete(tid)
    assert todos.get(tid).due_date == (d1 + timedelta(days=1)).isoformat()


def test_alarm_ack_done_uses_the_occurrence_in_its_id(monkeypatch):
    d0 = clock.today()
    d1 = d0 + timedelta(days=1)
    tid = todos.add("吃药", d0.isoformat(), "08:00", True, "daily")
    _at(monkeypatch, d0, "08:00")
    aid = alarms.upcoming()[0].id
    _at(monkeypatch, d0, "08:40")  # 确认晚到（设备离线时攒着的），这时已经推到明天
    alarms.ack(aid, "done")
    assert todos.get(tid).due_date == d1.isoformat()
    _at(monkeypatch, d1, "08:00")
    aid = alarms.upcoming()[0].id
    alarms.ack(aid, "done")
    assert todos.get(tid).due_date == (d1 + timedelta(days=1)).isoformat()


def test_missed_alarm_still_rings_late_and_snooze_survives_rollover(monkeypatch, client, device_headers):
    d0 = clock.today()
    tid = todos.add("吃维生素片", d0.isoformat(), "22:00", True, "daily")
    _at(monkeypatch, d0, "22:20")  # 设备 22:00 在重启 / 没联网，回来时还要补响
    ups = alarms.upcoming()
    assert [a.title for a in ups] == ["吃维生素片"]
    # 设备来取提醒画面 = 响了：最近记录里留一条（只记一次）
    for _ in range(2):
        client.get(f"/api/device/frame?view=alarm&alarm={ups[0].id}", headers=device_headers)
    rang = [e for e in db.recent_events(10) if e["source"] == "alarm"]
    assert len(rang) == 1 and "到点提醒：吃维生素片（22:00，晚了 20 分钟）" == rang[0]["reply"]
    alarms.ack(ups[0].id, "snooze")  # 22:20 稍后 10 分钟 → 22:30
    _at(monkeypatch, d0, "23:01")  # 以前 22:30 就会被推到明天，稍后的提醒也没了；现在从稍后的时间算 60 分钟
    assert [a.local().strftime("%H:%M") for a in alarms.upcoming()] == ["22:30"]
    assert todos.get(tid).due_date == d0.isoformat()
    _at(monkeypatch, d0, "23:31")  # 稍后的时间也过了 60 分钟：推到明天
    d1 = d0 + timedelta(days=1)
    assert [a.local() for a in alarms.upcoming()] == [datetime(d1.year, d1.month, d1.day, 22, 0, tzinfo=clock.tz())]
    assert todos.get(tid).due_date == d1.isoformat()


def test_dismissed_alarm_does_not_ring_again():
    ringing = clock.now() - timedelta(seconds=20)
    tid = todos.add("倒垃圾", ringing.date().isoformat(), ringing.strftime("%H:%M"), True)
    alarms.ack(alarms.upcoming()[0].id, "dismiss")
    assert alarms.upcoming() == [] and not todos.get(tid).done


# ---------------------------------------------------------------- 备忘录

def test_memo_ops():
    r = memos.apply_ops([MemoOp(action="add", title="护照", body="护照在书房抽屉")])
    assert r.changes == ["+ 备忘 护照"]
    mid = memos.list_memos()[0].id
    memos.apply_ops([MemoOp(action="update", memo_id=mid, body="护照在卧室保险箱")])
    assert memos.get(mid).body == "护照在卧室保险箱" and memos.get(mid).title == "护照"
    assert memos.apply_ops([MemoOp(action="delete", memo_id=mid)]).changes == ["− 备忘 护照"]


# ---------------------------------------------------------------- AI 提供方

def test_inline_refs_removes_defs():
    schema = llm.inline_refs(AssistantResult.model_json_schema())
    assert "$defs" not in str(schema) and "$ref" not in str(schema)
    assert schema["properties"]["todos"]["items"]["properties"]["repeat"]["enum"][0] == "none"


def test_deepseek_parallel_respond_calls_are_merged(monkeypatch):
    # V4.1-Flash-1214 会并行调用工具：一句话的几件事拆成几次 respond，一模一样的那次只算一遍
    todo = {"reply": "好的，明早八点提醒你。", "todos": [{"action": "add", "title": "买牛奶", "due_date": "2026-12-15",
                                                     "due_time": "08:00", "remind": True}], "show": "todos"}
    memo = {"reply": "护照位置记下了。", "memos": [{"action": "add", "title": "护照", "body": "书房第二个抽屉"}],
            "show": "memos"}
    blocks = [{"type": "tool_use", "name": "respond", "input": x} for x in (todo, memo, todo)]
    monkeypatch.setattr(llm, "messages", lambda **kw: {"content": blocks, "stop_reason": "tool_use"})
    data, _ = llm.structured("sys", "hi", AssistantResult)
    assert [t.title for t in data.todos] == ["买牛奶"] and [m.title for m in data.memos] == ["护照"]
    assert data.reply == "好的，明早八点提醒你。护照位置记下了。" and data.show == "todos"


def test_requires_deepseek_key():
    db.set_setting("anthropic_api_key", "old-key")
    with pytest.raises(llm.LLMError, match="DeepSeek API key"):
        llm.structured("s", "u", AssistantResult)


# ---------------------------------------------------------------- 助手

def test_assistant_applies_reminders_and_memos(monkeypatch):
    tomorrow = (clock.today() + timedelta(days=1)).isoformat()
    captured = {}
    claude_watch.handle({"session_id": "s1", "cwd": "/home/me/paper"}, "UserPromptSubmit")

    def fake_structured(system, user, schema):
        captured["user"] = user
        return AssistantResult(
            todos=[TodoOp(action="add", title="评审会", due_date=tomorrow, due_time="15:00", remind=True)],
            memos=[MemoOp(action="add", title="测试服务器", body="地址 10.0.0.8，账号 test")],
            show="memos", reply="都记好了。"), "deepseek-flash"
    monkeypatch.setattr(llm, "structured", fake_structured)
    out = assistant.run("明天三点提醒我评审会，再记一下测试服务器地址")
    assert not out.error and out.reply == "都记好了。" and out.show == "memos"
    assert len(out.changes) == 2, out.changes
    assert todos.list_open()[0].remind and memos.list_memos()[0].title == "测试服务器"
    assert "用户说：明天三点提醒我评审会" in captured["user"] and "现在：" in captured["user"]
    assert "paper（在干活）" in captured["user"]
    # 第二句能看到上一句的对话
    assistant.run("再来一句")
    assert "最近对话" in captured["user"] and "都记好了" in captured["user"]


def test_unconfirmed_alarm_rings_again_every_few_minutes(monkeypatch, client, device_headers):
    """2026-12-02：只说一句话容易错过。没人按键的提醒设备每 5 分钟再响，最多到过点 60 分钟；每次在最近记录里留一条。"""
    alarms._rang.clear()  # 别的测试记过同一个 id（每个测试都是新库，id 会重复）
    d0 = clock.today()
    todos.add("吃维生素片", d0.isoformat(), "22:00", True, "daily")
    _at(monkeypatch, d0, "22:00")
    cfg = client.get("/api/device/config", headers=device_headers).json()
    assert cfg["alarm_repeat_s"] == 300 and cfg["alarm_repeat_window_s"] == 600  # 最多响 3 次：过点、+5、+10 分钟
    aid = alarms.upcoming()[0].id
    for ring in (0, 1, 1):  # 同一次重复的画面取两遍只记一条
        r = client.get(f"/api/device/frame?view=alarm&alarm={aid}&ring={ring}", headers=device_headers)
        assert r.status_code == 200
    rang = [e["reply"] for e in db.recent_events(10) if e["source"] == "alarm"]
    assert rang == ["再次提醒：吃维生素片（22:00，第 2 次，前面都没人确认）", "到点提醒：吃维生素片（22:00）"]
    _at(monkeypatch, d0, "22:55")  # 一小时内还在列表里，设备照样能再响
    assert [a.id for a in alarms.upcoming()] == [aid]
    db.set_setting("alarm_repeat_minutes", "0")
    assert client.get("/api/device/config", headers=device_headers).json()["alarm_repeat_s"] == 0
    img = screens.render_alarm("吃维生素片", clock.now(), "todo", render.DeviceStatus(), ring=2, repeat_minutes=5)
    assert img.size == (render.W, render.H)


def test_unconfirmed_alarm_stops_after_three_rings(monkeypatch, client, device_headers):
    """2026-12-05：一直响太烦。没人确认的提醒一共最多响 3 次（次数在设置里改），最后一次写明“先不提醒了”。"""
    alarms._rang.clear()
    d0 = clock.today()
    todos.add("交水电费", d0.isoformat(), "20:00", True)
    _at(monkeypatch, d0, "20:00")
    aid = alarms.upcoming()[0].id
    assert not alarms.is_last_ring(0) and not alarms.is_last_ring(1) and alarms.is_last_ring(2)
    for ring in (0, 1, 2):
        assert client.get(f"/api/device/frame?view=alarm&alarm={aid}&ring={ring}", headers=device_headers).status_code == 200
    rang = [e["reply"] for e in db.recent_events(10) if e["source"] == "alarm"]
    assert "第 3 次" in rang[0] and "最后一次" in rang[0] and "最后一次" not in rang[1]
    # 固件：过点 + n × 间隔 ≤ 过点 + 窗口 才再响 → n 只能是 1、2
    repeat_s, window = 300, alarms.repeat_window_s()
    assert [n for n in range(1, 13) if n * repeat_s <= window] == [1, 2]
    assert [t.title for t in todos.list_open()] == ["交水电费"]  # 不响了，待办还在

    db.set_setting("alarm_max_rings", "1")  # 只响一次
    assert client.get("/api/device/config", headers=device_headers).json()["alarm_repeat_window_s"] == 0
    db.set_setting("alarm_max_rings", "99")  # 最多 12 次，而且不超过过点 60 分钟（之后提醒就不在列表里了）
    db.set_setting("alarm_repeat_minutes", "10")
    assert alarms.max_rings() == 12 and alarms.repeat_window_s() == alarms.GRACE_S
