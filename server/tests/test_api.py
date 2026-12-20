from datetime import timedelta
from urllib.parse import unquote

from fastapi.testclient import TestClient

from app import ai_models, assistant, audio, clock, db, deepseek, llm, memos, todos
from app.assistant import AssistantResult
from app.memos import MemoOp
from app.todos import TodoOp
from conftest import sine


def test_device_api_requires_token(client):
    assert client.get("/api/device/frame").status_code == 401
    assert client.get("/api/device/frame", headers={"X-Device-Token": "nope"}).status_code == 401


def test_frame_screens_and_not_modified(client, device_headers):
    r = client.get("/api/device/frame?screen=0", headers=device_headers)
    assert r.status_code == 200 and len(r.content) == 15000
    assert r.headers["x-page"] == "home" and r.headers["x-clock"] == "8,0,232,88"
    assert int(r.headers["x-screens"]) == 5 and int(r.headers["x-time"]) > 0
    h = r.headers["x-frame-hash"]
    assert client.get(f"/api/device/frame?screen=0&have={h}", headers=device_headers).status_code == 304
    pages_seen = [client.get(f"/api/device/frame?screen={i}", headers=device_headers).headers["x-page"]
                  for i in range(5)]
    assert pages_seen == ["home", "claude", "plan", "todos", "memos"]  # 只有提醒、备忘、Claude Code
    r = client.get("/api/device/frame?screen=5", headers=device_headers)  # 越界就绕回
    assert r.headers["x-page"] == "home" and "x-clock" in r.headers
    assert db.get_device("test-dev")["battery"] == 77


def test_page_order_setting(client, device_headers):
    db.set_setting("pages", "memos,home,fridge,weather")  # 老设置里去掉了的页面不显示
    assert client.get("/api/device/frame?screen=0", headers=device_headers).headers["x-page"] == "memos"
    assert client.get("/api/device/frame?screen=0", headers=device_headers).headers["x-screens"] == "2"


def test_config_glyphs_patch(client, device_headers):
    cfg = client.get("/api/device/config", headers=device_headers).json()
    assert cfg["tz"] == "GMT0BST,M3.5.0/1,M10.5.0" and cfg["clock_24h"] and cfg["patch_rect"] == [0, 236, 400, 64]
    assert cfg["offline"] is None  # 设备收到 null 会删掉以前存的离线包（连同 DeepSeek key）
    assert "nfc_url" not in cfg and "font" in cfg
    g = client.get("/api/device/glyphs", headers=device_headers)
    assert g.content[:4] == b"GLY1" and g.headers["x-glyph-hash"] == cfg["glyph_hash"]
    p = client.get("/api/device/patch/listening", headers=device_headers)
    assert p.headers["x-rect"] == "0,236,400,64" and len(p.content) == 3200
    assert client.get("/api/device/offline/kit", headers=device_headers).status_code == 404


def test_alarms_and_ack(client, device_headers):
    ringing = clock.now() - timedelta(seconds=20)
    tid = todos.add("交周报", ringing.date().isoformat(), ringing.strftime("%H:%M"), True)
    lst = client.get("/api/device/alarms", headers=device_headers).json()
    assert len(lst["alarms"]) == 1 and lst["alarms"][0]["kind"] == "todo"
    aid = lst["alarms"][0]["id"]
    r = client.get(f"/api/device/frame?view=alarm&alarm={aid}", headers=device_headers)
    assert r.status_code == 200 and r.headers["x-view"] == "alarm"
    # 设备不出声：没有提醒的语音（设备拿不到就只亮屏、闪灯）
    assert client.get(f"/api/device/alarm/{aid}/audio", headers=device_headers).status_code == 404
    r = client.post("/api/device/alarm/ack", json={"id": aid, "action": "done"}, headers=device_headers)
    assert r.json()["ok"] and todos.get(tid).done
    assert client.get("/api/device/alarms", headers=device_headers).json()["alarms"] == []


def test_voice_pipeline_with_mocks(client, device_headers, monkeypatch):
    calls = {}

    def fake_asr(wav):
        calls["asr"] = len(wav)
        return "明天下午三点提醒我开评审会，再记一下测试服务器地址是十点零点零点八"

    def fake_structured(system, user, schema):
        calls["ai"] = user
        tomorrow = (clock.today() + timedelta(days=1)).isoformat()
        return AssistantResult(
            todos=[TodoOp(action="add", title="评审会", due_date=tomorrow, due_time="15:00", remind=True)],
            memos=[MemoOp(action="add", title="测试服务器", body="地址 10.0.0.8")],
            show="todos", reply="好的，明天下午三点提醒你，地址也记下了。"), "deepseek-flash"

    monkeypatch.setattr(deepseek, "transcribe", fake_asr)
    monkeypatch.setattr(llm, "structured", fake_structured)

    wav = audio.build_wav(sine(16000, 220, 1.0), 16000)
    r = client.post("/api/device/voice?beep=900&wait=300", content=wav,
                    headers={**device_headers, "X-Audio-Rate": "16000", "Content-Type": "audio/wav"})
    body = r.json()
    assert r.status_code == 200, body
    assert body["timings_ms"]["dev_beep"] == 900 and body["timings_ms"]["dev_wait"] == 300
    assert not body["error"] and len(body["changes"]) == 2
    assert body["screen"] == 3  # 待办是第 4 屏（首页、Claude、工作计划之后）
    assert body["audio"] is None and "task" not in body  # 只要语音输入：不朗读，也不联网查
    assert "用户说：明天下午三点提醒我开评审会" in calls["ai"]
    assert client.get("/api/device/frame?view=voice", headers=device_headers).status_code == 200
    assert todos.list_open()[0].title == "评审会" and memos.list_memos()[0].title == "测试服务器"
    assert client.get("/api/device/audio/whatever", headers=device_headers).status_code == 404
    assert not hasattr(deepseek, "synthesize")


def test_silence_skips_asr(client, device_headers, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("ASR should not be called for silence")
    monkeypatch.setattr(deepseek, "transcribe", boom)
    wav = audio.build_wav(sine(16000, 220, 1.0, amp=0.0), 16000)
    body = client.post("/api/device/voice", content=wav, headers=device_headers).json()
    assert body["error"] and "没有听到" in body["reply"]


def test_missing_keys_give_readable_error(client, device_headers):
    wav = audio.build_wav(sine(16000, 220, 1.0), 16000)
    body = client.post("/api/device/voice", content=wav, headers=device_headers).json()
    assert body["error"] and "DeepSeek API key" in body["reply"] and body["audio"] is None


def test_web_pages_forms_and_lan_auth(client, device_headers):
    for path in ("/", "/todos", "/memos", "/settings", "/preview/screen/0.png",
                 "/preview/voice.png", "/preview/alarm.png"):
        assert client.get(path).status_code == 200, path
    for gone in ("/fridge", "/nfc", "/settings/test-tts.wav", "/api/app/overview"):
        assert client.get(gone).status_code in (401, 404), gone
    assert client.post("/todos", data={"title": "写周报", "due_date": "", "due_time": "", "repeat": "none"},
                       follow_redirects=False).status_code == 303
    assert client.post("/memos", data={"title": "", "body": "VPN 用公司的那个"}, follow_redirects=False).status_code == 303
    assert "VPN 用公司的那个" in client.get("/memos").text and "写周报" in client.get("/todos").text
    home = client.get("/").text
    assert "Claude Code" in home and "冰箱" not in home and "天气" not in home

    from app.main import app
    token = db.ensure_web_token()
    with TestClient(app, client=("192.168.1.50", 5555), base_url="http://192.168.1.10:8781") as lan:
        assert lan.get("/").status_code == 401
        assert lan.get(f"/?t={device_headers['X-Device-Token']}").status_code == 401  # 设备令牌进不了网页
        r = lan.get(f"/?t={token}", follow_redirects=False)
        # cookie 名和家用版（fridge_auth）不一样：cookie 不分端口，两个版本在同一台电脑上会互相顶掉
        assert r.status_code == 303 and "note4m_auth" in r.headers["set-cookie"]
        assert lan.get("/").status_code == 200  # cookie 已保存


def test_settings_ai_and_general(client):
    r = client.post("/settings/ai", data={"assistant_model": "claude-opus-5-5", "assistant_effort": "xhigh",
                                          "anthropic_api_key": "old-key", "deepseek_api_key": "example-test-abcd"},
                    follow_redirects=False)
    assert ai_models.choice("assistant") == ("deepseek-flash", "low")
    assert "不支持" in unquote(r.headers["location"])
    assert not db.get_setting("anthropic_api_key")
    client.post("/settings/ai", data={"assistant_effort": "high"})
    assert ai_models.choice("assistant") == ("deepseek-flash", "high")
    page = client.get("/settings").text
    assert 'name="assistant_model"' not in page and 'name="assistant_effort"' in page
    assert "DeepSeek V4.1 Flash（1214）" in page and "anthropic" not in page.lower()
    assert "abcd" in page and "example-test-abcd" not in page
    assert "还没配置" not in client.get("/").text
    for gone in ("朗读音色", "联网查询", "天气地点", "番茄钟", "小票", "offline_deepseek_key"):
        assert gone not in page, gone
    client.post("/settings/general", data={"timezone": "Asia/Shanghai", "time_format": "12",
                                           "sleep_seconds": "900", "snooze_minutes": "5", "clock_minutes": "1",
                                           "public_host": "", "pages_order": "home,memos,todos"})
    assert clock.tz_name() == "Asia/Shanghai" and not clock.use_24h()
    assert db.get_setting("pages") == "home,memos,todos" and db.get_setting("snooze_minutes") == "5"


def test_text_command(client, monkeypatch):
    monkeypatch.setattr(llm, "structured", lambda s, u, schema: (AssistantResult(reply="今天下午三点有评审会。"), "m"))
    r = client.post("/command", data={"text": "今天有什么安排"}, follow_redirects=False)
    assert r.status_code == 303 and "%E4%BB%8A%E5%A4%A9" in r.headers["location"]
    assert assistant._recent_conversation()[-1] == ("assistant", "今天下午三点有评审会。")
