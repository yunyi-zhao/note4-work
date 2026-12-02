"""把 Wi-Fi、服务器地址和设备令牌写进固件工程的 main/fridge_config_local.h（已被 .gitignore 忽略）。

  .venv\\Scripts\\python -m app.firmware_config C:\\dev\\note4\\fridge-firmware

命令行方式会保留文件里已有的 Wi-Fi 名称和密码；控制台（control_panel.pyw）里填 Wi-Fi 时调用 write()。

备用 Wi-Fi（FRIDGE_WIFI_EXTRA_SSIDS）和主 Wi-Fi 同一个密码：主网络连不上或断线时，设备按顺序换着试。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from . import db, netinfo

PORT = 8780


def config_path(project: Path) -> Path:
    return Path(project) / "main" / "fridge_config_local.h"


def _c_string(v: str) -> str:
    # json.dumps 生成的转义在 C 字符串里同样合法（中文 SSID 原样保留为 UTF-8）
    return json.dumps(v, ensure_ascii=False)


def _parse_c_string(literal: str) -> str:
    literal = literal.strip()
    try:
        value = json.loads(literal)
        return value if isinstance(value, str) else literal
    except json.JSONDecodeError:
        return literal.strip('"')


_C_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def read_values(project: Path) -> dict[str, str]:
    """已有配置文件里的 #define，字符串已去掉引号和转义。"""
    values: dict[str, str] = {}
    path = config_path(project)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r'^#define\s+(FRIDGE_\w+)\s+(.*)$', line.strip())
            if m:
                values[m.group(1)] = _parse_c_string(m.group(2))
    return values


def read_extra_ssids(project: Path) -> list[str]:
    """备用 Wi-Fi 名称（#define FRIDGE_WIFI_EXTRA_SSIDS {"a", "b"}）。"""
    literal = read_values(project).get("FRIDGE_WIFI_EXTRA_SSIDS", "")
    return [_parse_c_string(m.group(0)) for m in _C_STRING.finditer(literal)]


def parse_ssid_list(text: str) -> list[str]:
    """控制台里填的“a, b，c”拆成名称列表（逗号 / 中文逗号 / 顿号 / 换行都算分隔），去空、去重。"""
    names: list[str] = []
    for part in re.split(r"[,，、\n]", text):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return names


def validate_wifi(ssid: str, password: str) -> str | None:
    """返回错误说明；没问题返回 None。"""
    if not ssid:
        return "Wi-Fi 名称不能为空"
    if len(ssid.encode("utf-8")) > 32:
        return "Wi-Fi 名称太长（最多 32 字节，一个汉字算 3 字节）"
    if password and not 8 <= len(password.encode("utf-8")) <= 63:
        return "Wi-Fi 密码要 8–63 个字符（开放网络留空）"
    return None


def validate_extra_ssids(names: list[str]) -> str | None:
    for name in names:
        if len(name.encode("utf-8")) > 32:
            return f"备用 Wi-Fi 名称太长：{name}（最多 32 字节，一个汉字算 3 字节）"
    if len(names) > 8:
        return "备用 Wi-Fi 最多 8 个"
    return None


def render(ssid: str, password: str, extra_ssids: list[str] | None = None) -> str:
    extra = [n for n in (extra_ssids or []) if n != ssid]
    lines = [
        "// 由 fridge/server 的 app.firmware_config 生成。含 Wi-Fi 密码和设备令牌，不要提交到 git。",
        "#pragma once",
        "",
        "// 家里 Wi-Fi（只支持 2.4 GHz）",
        f"#define FRIDGE_WIFI_SSID {_c_string(ssid)}",
        f"#define FRIDGE_WIFI_PASSWORD {_c_string(password)}",
        "// 备用 Wi-Fi（密码和上面相同）：连不上或断线时按顺序换着试",
        "#define FRIDGE_WIFI_EXTRA_SSIDS {" + ", ".join(_c_string(n) for n in extra) + "}",
        "",
        "// 后端：先按 mDNS 名称找（电脑 IP 变了也能找到），找不到再用备用 IP",
        f"#define FRIDGE_SERVER_MDNS {_c_string(netinfo.mdns_host())}",
        f"#define FRIDGE_SERVER_IP {_c_string(netinfo.public_host())}",
        f"#define FRIDGE_SERVER_PORT {PORT}",
        f"#define FRIDGE_DEVICE_TOKEN {_c_string(db.get_setting('device_token'))}",
        "",
    ]
    return "\n".join(lines)


def write(project: Path, ssid: str | None = None, password: str | None = None,
          extra_ssids: list[str] | None = None) -> bool:
    """写配置文件；ssid / password / extra_ssids 为 None 时沿用文件里的。内容没变就不写（避免触发重新编译）。

    返回是否真的改了文件。
    """
    path = config_path(project)
    if not path.parent.is_dir():
        raise FileNotFoundError(f"not a firmware project: {project}")
    old = read_values(project)
    text = render(
        old.get("FRIDGE_WIFI_SSID", "") if ssid is None else ssid,
        old.get("FRIDGE_WIFI_PASSWORD", "") if password is None else password,
        read_extra_ssids(project) if extra_ssids is None else extra_ssids,
    )
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    project = Path(argv[1])
    try:
        changed = write(project)
    except FileNotFoundError as exc:
        print(exc)
        return 2
    print(f"{'wrote' if changed else 'unchanged'} {config_path(project)}")
    if not read_values(project).get("FRIDGE_WIFI_SSID"):
        print("提示：还需要在这个文件里填上 FRIDGE_WIFI_SSID 和 FRIDGE_WIFI_PASSWORD（或用控制台填）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
