import hashlib
import struct
from datetime import datetime, timedelta

import pytest


def fake_bin(version: str = "20261129.193015", project: str = "note4_fridge", size: int = 8192) -> bytes:
    """够 ota.parse 用的假镜像：0xE9 开头，偏移 32 处是 esp_app_desc_t。"""
    data = bytearray(size)
    data[0] = 0xE9
    struct.pack_into("<I", data, 32, 0xABCD5432)
    base = 48
    data[base:base + len(version)] = version.encode()
    data[base + 32:base + 32 + len(project)] = project.encode()
    data[base + 64:base + 72] = b"19:30:15"
    data[base + 80:base + 91] = b"Nov 29 2026"
    data[base + 96:base + 102] = b"v5.5.6"
    data[-1] = 0x5A
    return bytes(data)


def test_parse_reads_app_desc():
    from app import ota
    img = ota.parse(fake_bin())
    assert (img.version, img.project, img.idf) == ("20261129.193015", "note4_fridge", "v5.5.6")
    assert img.built == "Nov 29 2026 19:30:15"
    assert img.sha256 == hashlib.sha256(fake_bin()).hexdigest()


def test_parse_matches_real_build_layout():
    """真编译出来的固件（有的话）也能读出工程名，确认偏移没算错。"""
    from pathlib import Path

    from app import ota
    real = Path(r"C:\dev\note4\fridge-firmware\build\note4_fridge.bin")
    if not real.exists():
        pytest.skip("没有编译好的固件")
    img = ota.parse(real.read_bytes()[:4096])
    assert img.project == "note4_fridge" and img.idf.startswith("v5.")


@pytest.mark.parametrize("data, msg", [
    (b"\x00" * 1024, "不是 ESP32"),
    (b"\xE9" + b"\x00" * 1023, "版本信息"),
])
def test_parse_rejects_garbage(data, msg):
    from app import ota
    with pytest.raises(ValueError, match=msg):
        ota.parse(data)


@pytest.mark.parametrize("kwargs, msg", [
    ({"project": "other_app"}, "不是 note4_fridge"),
    ({"version": "1"}, "时间戳"),
])
def test_publish_rejects_wrong_image(kwargs, msg):
    from app import ota
    with pytest.raises(ValueError, match=msg):
        ota.publish(fake_bin(**kwargs))
    assert ota.current() is None


def test_publish_rejects_oversized(monkeypatch):
    from app import ota
    monkeypatch.setattr(ota, "APP_SLOT_BYTES", 4096)
    with pytest.raises(ValueError, match="超过程序槽"):
        ota.publish(fake_bin())


@pytest.mark.parametrize("a, b, expected", [
    ("20261129.193015", "20261129.180000", True),
    ("20261129.193015", "20261129.193015", False),
    ("20261129.180000", "20261129.193015", False),
    ("20261129.193015", "0.1.0", True),       # 旧固件
    ("20261129.193015", "1", True),           # 没写 version.txt
    ("20261129.193015", None, True),
    ("1", "0.1.0", False),                    # 推送的不是时间戳：从不推
])
def test_newer(a, b, expected):
    from app import ota
    assert ota.newer(a, b) is expected


def test_publish_keeps_only_latest_and_offers_only_newer(temp_db):
    from app import ota
    ota.publish(fake_bin("20261129.180000"))
    ota.publish(fake_bin("20261129.193015"))
    files = sorted(p.name for p in ota.firmware_dir().glob("*.bin"))
    assert files == ["20261129.193015.bin"]
    assert ota.firmware_dir().parent == temp_db.parent  # 测试用临时目录，不碰真的 data/
    offer = ota.offer_for("20261129.180000")
    assert offer == {"version": "20261129.193015", "size": 8192,
                     "sha256": hashlib.sha256(fake_bin("20261129.193015")).hexdigest(),
                     "url": "/api/device/firmware/20261129.193015"}
    assert ota.offer_for("20261129.193015") is None   # 已经是这版
    assert ota.offer_for("20261130.080000") is None   # USB 刷了更新的：不降级
    ota.cancel()
    assert ota.current() is None and ota.offer_for("0.1.0") is None


def test_config_offers_firmware_and_download_counts(client, device_headers):
    from app import db, ota
    data = fake_bin("20261215.004724")
    ota.publish(data)
    old = {**device_headers, "X-Fw": "20261214.232413"}
    cfg = client.get("/api/device/config", headers=old).json()
    assert cfg["ota"]["version"] == "20261215.004724"

    assert client.get(cfg["ota"]["url"]).status_code == 401                      # 要设备令牌
    assert client.get("/api/device/firmware/20261129.000000", headers=old).status_code == 404
    r = client.get(cfg["ota"]["url"], headers=old)
    assert r.status_code == 200 and r.content == data
    assert r.headers["content-length"] == str(len(data))
    assert db.get_int_setting("ota_downloads", 0) == 1

    new = {**device_headers, "X-Fw": "20261215.004724"}
    assert client.get("/api/device/config", headers=new).json()["ota"] is None
    assert db.get_setting("ota_done") == "20261215.004724"
    events = [e["reply"] for e in db.recent_events(10) if e["source"] == "ota"]
    assert any("已更新到固件 12-15 00:47" in e for e in events)
    assert any("开始下载固件" in e for e in events)


def test_old_firmware_without_ota_support_still_gets_plain_config(client, device_headers):
    cfg = client.get("/api/device/config", headers=device_headers).json()
    assert cfg["ota"] is None  # 没推送


def _device(fw="20261129.180000", battery=80, charging=0, seen=None):
    return {"firmware": fw, "battery": battery, "charging": charging,
            "last_seen": (seen or datetime.now()).isoformat(timespec="seconds")}


def test_status_progression():
    from app import db, ota
    assert ota.status(_device()).state == "none"
    ota.publish(fake_bin("20261129.193015"))
    s = ota.status(_device(), sleep_seconds=300)
    assert s.state == "waiting" and "最多 5 分钟" in s.text
    assert "低于 30%" in ota.status(_device(battery=12)).text
    assert ota.status(_device(battery=12, charging=1)).state == "waiting"
    assert "低于" not in ota.status(_device(battery=12, charging=1)).text

    ota.note_download("dev", "20261129.193015")
    assert ota.status(_device()).state == "installing"
    later = datetime.now() + timedelta(minutes=5)
    assert ota.status(_device(seen=later)).state == "retry"
    ota.note_download("dev", "20261129.193015")
    assert ota.status(_device(seen=later)).state == "retry"
    ota.note_download("dev", "20261129.193015")
    db.set_setting("ota_last_download", str(int(datetime.now().timestamp()) - 600))
    assert ota.status(_device()).state == "failed"

    assert ota.status(_device(fw="20261129.193015")).state == "done"
    assert "还新" in ota.status(_device(fw="20261130.080000")).text
    assert ota.status(None).state == "waiting"
