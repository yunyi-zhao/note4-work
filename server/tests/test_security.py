"""2026-12-15 仓库公开后做的安全检查：每条对应一种别人看了代码就能用的攻击。"""
import logging

import pytest
from fastapi.testclient import TestClient

from app import db, memos, security


def _client(host="127.0.0.1", base="http://127.0.0.1:8781"):
    from app.main import app
    return TestClient(app, client=(host, 50000), base_url=base)


def test_dns_rebinding_hosts_are_refused(client):
    """恶意网站把自己的域名解析到 127.0.0.1：Host 是它的域名，必须拒绝（否则它的脚本能读设置页、备忘录）。"""
    with _client(base="http://evil.example:8781") as c:
        for path in ("/", "/settings", "/memos", "/api/device/config"):
            assert c.get(path).status_code == 400, path
    for base in ("http://localhost:8781", "http://[::1]:8781", "http://192.168.1.10:8781"):
        with _client(base=base) as c:
            assert c.get("/").status_code == 200, base
    from app import netinfo
    with _client(base=f"http://{netinfo.mdns_host()}.local:8781") as c:
        assert c.get("/").status_code == 200
    db.set_os_setting("public_host", "laptop.example.lan")  # 设置里填了对外地址：那个名字也认
    with _client(base="http://laptop.example.lan:8781") as c:
        assert c.get("/").status_code == 200


def test_cross_site_writes_are_refused(client):
    """别的网站让浏览器往本机提交表单（删待办、改 key、配对 USB 上的设备）。"""
    form = {"title": "x", "due_date": "", "due_time": "", "repeat": "none"}
    assert client.post("/todos", data=form, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/todos", data=form, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/todos", data=form, headers={"Origin": "null"}).status_code == 403
    assert client.post("/settings/clear/deepseek_api_key", headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post("/pair", data={"port": "COM3"}, headers={"Origin": "http://evil.example"}).status_code == 403
    # 同源的浏览器请求、不带 Origin 的（curl、钩子）照常
    ok = {"Origin": "http://127.0.0.1:8781", "Sec-Fetch-Site": "same-origin"}
    assert client.post("/todos", data=form, headers=ok, follow_redirects=False).status_code == 303
    assert client.post("/todos", data=form, follow_redirects=False).status_code == 303


def test_hook_refuses_browser_posts(client):
    """网页里的 fetch(no-cors, text/plain) 也能 POST：带着别的网站的 Origin，不收（假会话会让设备亮屏）。"""
    body = '{"session_id": "evil", "hook_event_name": "PermissionRequest", "message": "x"}'
    r = client.post("/api/codex/hook?event=PermissionRequest", content=body,
                    headers={"Origin": "http://evil.example", "Content-Type": "text/plain"})
    assert r.status_code == 403
    assert client.post("/api/codex/hook?event=Stop", json={"session_id": "ok"}).status_code == 204


def test_forwarded_requests_are_not_local(client):
    """经过本机上的反向代理 / 隧道进来的请求，看起来也来自 127.0.0.1：不能当成本机。"""
    for h in ({"X-Forwarded-For": "203.0.113.9"}, {"Forwarded": "for=203.0.113.9"}, {"Via": "1.1 proxy"}):
        assert client.get("/settings", headers=h).status_code == 401, h
        assert client.post("/api/codex/hook", json={}, headers=h).status_code == 401, h
    assert client.get("/settings").status_code == 200


def test_device_token_does_not_open_the_web_ui(client, device_headers):
    """设备令牌在局域网里明文传：被截到了也只能冒充设备，进不了网页。手机访问令牌可以换。"""
    with _client(host="192.168.1.50", base="http://192.168.1.10:8781") as lan:
        assert lan.get(f"/?t={device_headers['X-Device-Token']}").status_code == 401
        old = db.ensure_web_token()
        assert old != device_headers["X-Device-Token"]
        assert lan.get(f"/?t={old}").status_code == 200
        assert client.post("/settings/rotate-web-token", follow_redirects=False).status_code == 303
        assert lan.get("/").status_code == 401  # 以前的 cookie 作废
        assert lan.get(f"/?t={old}").status_code == 401
        assert lan.get(f"/?t={db.ensure_web_token()}").status_code == 200
        assert lan.post("/settings/rotate-web-token").status_code == 403  # 只能在这台电脑上换
    page = client.get("/settings").text
    assert device_headers["X-Device-Token"] not in page and db.ensure_web_token() in page


def test_titles_cannot_break_out_of_inline_scripts(client):
    """标题里的 ' 以前会跳出 onclick 里的 JS 字符串（&#39; 在执行前就被浏览器解码了）。"""
    evil = "'+alert(1)+'"
    memos.add(evil, "x")
    client.post("/todos", data={"title": evil, "due_date": "", "due_time": "", "repeat": "none"})
    for path in ("/memos", "/todos"):
        page = client.get(path).text
        assert "confirm('" not in page  # 不再把标题拼进脚本
        for line in page.splitlines():
            if "onclick" in line:
                on = line.split('onclick="', 1)[1].split('"', 1)[0]
                assert "alert" not in on, (path, on)


def test_device_id_is_validated(client, device_headers):
    assert client.get("/api/device/config", headers={**device_headers, "X-Device-Id": "a'+b"}).status_code == 400
    assert client.get("/api/device/config", headers={**device_headers, "X-Device-Id": "x" * 33}).status_code == 400
    # 非 ASCII 的令牌以前让 compare_digest 抛 TypeError（500）
    bad = {**device_headers, "X-Device-Token": "令牌".encode()}
    assert client.get("/api/device/config", headers=bad).status_code == 401


def test_request_bodies_are_capped(client, device_headers, monkeypatch):
    from app import device_api, web
    monkeypatch.setattr(device_api, "VOICE_MAX_BYTES", 1000)
    assert client.post("/api/device/voice", content=b"x" * 2000, headers=device_headers).status_code == 413
    monkeypatch.setattr(web, "HOOK_MAX_BYTES", 1000)
    assert client.post("/api/codex/hook", content=b"x" * 2000).status_code == 413


def test_access_log_hides_the_token():
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4:5", "GET", "/memos?x=1&t=SECRET123", "1.1", 303), None)
    security.RedactToken().filter(rec)
    assert "SECRET123" not in rec.getMessage() and "t=***" in rec.getMessage()


@pytest.mark.parametrize("host,ok", [("127.0.0.1:8781", True), ("[::1]:8781", True), ("LOCALHOST", True),
                                     ("evil.example", False), ("", False), ("127.0.0.1.evil.example", False)])
def test_hostname_parsing(host, ok):
    class R:
        headers = {"host": host}
    assert security.host_allowed(R()) is ok


# ---------------------------------------------------------------- 安装 / 卸载

def test_data_folder_must_not_be_a_drive_or_someone_elses_folder(tmp_path):
    import run_server
    from pathlib import Path
    assert run_server.unsafe_data_dir(Path(tmp_path.anchor))  # 整个盘 / 根目录
    assert run_server.unsafe_data_dir(Path.home())
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "thesis.docx").write_text("x")
    assert run_server.init_data_dir(busy)  # 已经有别的文件
    assert run_server.init_data_dir(tmp_path / "NOTE4Mobile") is None  # 新文件夹可以
    assert run_server.init_data_dir(tmp_path / "NOTE4Mobile") is None  # 再装一次（有标记文件）也可以


def test_removing_data_deletes_only_our_files(tmp_path):
    import run_server
    from app import product
    d = tmp_path / "NOTE4Mobile"
    assert run_server.init_data_dir(d) is None
    for name in (product.DB_NAME, product.DB_NAME + "-wal", "offline_font_abc.bin"):
        (d / name).write_bytes(b"x")
    (d / "firmware").mkdir()
    (d / "firmware" / "20261215.000000.bin").write_bytes(b"x")
    (d / "my-notes.txt").write_text("别人的文件")
    msg = run_server.remove_data_dir(d)
    assert (d / "my-notes.txt").exists() and not (d / product.DB_NAME).exists() and "留着" in msg
    assert not (d / product.DATA_MARKER).exists() and not (d / "firmware").exists()
    (d / "my-notes.txt").unlink()
    other = tmp_path / "other"
    other.mkdir()
    (other / product.DB_NAME).write_bytes(b"x")
    assert "没删" in run_server.remove_data_dir(other) and (other / product.DB_NAME).exists()  # 没有标记文件：不碰


def test_hooks_with_our_name_in_a_path_are_not_ours(tmp_path):
    import json

    from app import hooks_setup
    path = tmp_path / "settings.json"
    mine = {"type": "command", "command": "python ~/code/note4-mobile/notify.py"}
    path.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [mine]}]}}), encoding="utf-8")
    hooks_setup.install(8781, path)
    hooks_setup.uninstall(path)
    assert json.loads(path.read_text(encoding="utf-8"))["hooks"]["Stop"] == [{"hooks": [mine]}]


def test_dependency_lock_matches_requirements():
    """Ubuntu 安装和 Windows 打包都按 requirements-lock.txt（带 SHA-256）装：版本要和 requirements-server.txt 一致。"""
    import re
    from pathlib import Path
    server = Path(__file__).resolve().parents[1]
    lock = (server / "requirements-lock.txt").read_text(encoding="utf-8").lower()
    for line in (server / "requirements-server.txt").read_text(encoding="utf-8").splitlines():
        m = re.match(r"([A-Za-z0-9_.-]+)(\[[^\]]*\])?==([^\s;]+)", line.strip())
        if m:
            name = m.group(1).lower().replace("_", "-")
            assert re.search(rf"^{re.escape(name)}=={re.escape(m.group(3))} ", lock, re.M), name
    assert "--hash=sha256:" in lock