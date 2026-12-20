import os
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["FRIDGE_NO_MDNS"] = "1"
os.environ["FRIDGE_NO_BACKGROUND"] = "1"  # 测试里不开后台线程（Claude Code 提醒、画字库）


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("FRIDGE_DB", str(tmp_path / "fridge.db"))
    # 仓库里的 server/bundled_firmware 有真固件：测试里默认当成没带固件（要用的测试自己换）
    from app import clock, ota
    monkeypatch.setattr(ota, "BUNDLE_DIR", tmp_path / "no-bundled-firmware")
    # 时区默认跟随电脑：测试里当成认不出（用 Europe/London），不随跑测试的电脑变
    monkeypatch.setattr(clock, "system_tz", lambda: None)
    yield tmp_path / "fridge.db"


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app
    # 和真的浏览器一样用 http://127.0.0.1:8781 打开（Host 不是 IP / localhost / mDNS 名的请求会被当成 DNS 重绑定拒掉）
    with TestClient(app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8781") as c:
        yield c


@pytest.fixture
def device_headers():
    from app import db
    return {"X-Device-Token": db.get_setting("device_token"), "X-Device-Id": "test-dev",
            "X-Battery": "77", "X-Charging": "0", "X-Fw": "0.1.0"}


def sine(rate: int, freq: float, seconds: float, amp: float = 0.4) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return (np.sin(2 * np.pi * freq * t) * amp * 32767).astype(np.int16)
