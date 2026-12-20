"""工作版升级到唯一的移动工作助手。"""

import sqlite3
from contextlib import closing

import pytest

import run_server
from app import ai_models, db, ota, product
from app.import_work import import_work


def legacy(path, profile):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(db.SCHEMA)
        conn.executemany("INSERT INTO settings VALUES (?, ?)", [
            ("profile", profile), ("deepseek_api_key", "old-key"), ("device_token", "old-pair"),
            ("assistant_model", "old-model"), ("ota_version", "20261213.022555"),
        ])
        conn.execute("""INSERT INTO todos (id,title,due_date,repeat,done,created_at,updated_at)
                     VALUES (8,'周报','2026-12-21','weekly',0,'a','b')""")
        conn.execute("INSERT INTO memos VALUES (2,'项目','笔记',0,'a','b'), (3,'已删除','旧笔记',1,'a','b')")
        conn.execute("INSERT INTO alarm_acks VALUES ('todo-8-abc','done','a'),('timer-3','done','b')")


def test_copy_only_work_items_into_fresh_db(tmp_path):
    old, folder = tmp_path / "fridge.db", tmp_path / "mobile"
    legacy(old, "work")
    original = old.read_bytes()
    assert run_server.init_data_dir(folder) is None
    assert import_work(old, folder) == (1, 1)
    target = folder / product.DB_NAME
    with closing(sqlite3.connect(target)) as db2:
        assert db2.execute("SELECT id,title,repeat FROM todos").fetchall() == [(8, "周报", "weekly")]
        assert db2.execute("SELECT title FROM memos").fetchall() == [("项目",)]
        assert db2.execute("SELECT alarm_id FROM alarm_acks").fetchall() == [("todo-8-abc",)]
        assert db2.execute("SELECT * FROM settings").fetchall() == [("profile", "work")]
    saved = target.read_bytes()
    with pytest.raises(FileExistsError):
        import_work(old, folder)
    assert old.read_bytes() == original and target.read_bytes() == saved


def test_refuse_home_unmarked_or_incomplete_database(tmp_path):
    source, folder = tmp_path / "fridge.db", tmp_path / "mobile"
    legacy(source, "home")
    with pytest.raises(ValueError, match="文件夹"):
        import_work(source, folder)
    assert run_server.init_data_dir(folder) is None
    with pytest.raises(ValueError, match="工作版"):
        import_work(source, folder)
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("UPDATE settings SET value='work' WHERE key='profile'")
        conn.execute("DROP TABLE memos")
    with pytest.raises(ValueError):
        import_work(source, folder)
    assert not (folder / product.DB_NAME).exists()


@pytest.mark.parametrize("fw", ["20261202.000558", "20261213.022555", "unknown", ""])
def test_generic_or_unknown_firmware_never_gets_mobile_ota(client, device_headers, fw):
    from tests.test_ota import fake_bin

    version = "20261215.004724"
    ota.publish(fake_bin(version))
    headers = {**device_headers, "X-Fw": fw}
    config = client.get("/api/device/config", headers=headers).json()
    assert config["ota"] is None and config["offline"] is None
    assert client.get(f"/api/device/firmware/{version}", headers=headers).status_code == 404
    assert "已停用无线更新" in client.get("/").text


def test_one_silent_product(client):
    assert set(ai_models.TASKS) == {"assistant"}
    assert ai_models.choice("assistant")[0] == "deepseek-flash"
    for path in ("/fridge", "/weather", "/settings/tts", "/api/device/voice/audio", "/api/device/offline/kit"):
        assert client.get(path).status_code == 404
    assert product.DEFAULT_PORT == 8781
    assert "1214" in client.get("/settings").text
