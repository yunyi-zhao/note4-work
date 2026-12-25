import struct
from datetime import timedelta

import numpy as np

from app import audio, codex_watch, clock, memos, pages, render, screens, todos
from conftest import sine


def test_blank_frame_is_all_white_bytes():
    img, _ = render.new_canvas()
    data = render.frame_bytes(img)
    assert len(data) == 15000 and set(data) == {0xFF}  # 1 = 白


def test_frame_bit_order_msb_left():
    img, _ = render.new_canvas()
    img.putpixel((0, 0), render.BLACK)   # 第 0 字节最高位
    img.putpixel((15, 1), render.BLACK)  # 第 1 行第 2 字节最低位
    data = render.frame_bytes(img)
    assert data[0] == 0x7F
    assert data[50 + 1] == 0xFE


def test_every_screen_renders_with_data():
    t = clock.today()
    for i in range(10):
        todos.add(f"待办{i}", (t + timedelta(days=i - 1)).isoformat(), "09:30" if i % 2 else None, bool(i % 2))
    for i in range(6):
        memos.add(f"备忘{i}", "很长的正文" * 20)
    for i in range(4):
        codex_watch.handle({"session_id": f"s{i}", "cwd": f"/home/me/project-with-a-long-name-{i}"}, "UserPromptSubmit")
    codex_watch.handle({"session_id": "s0", "message": "要你批准"}, "PermissionRequest")
    st = render.DeviceStatus(battery=50, charging=True)
    lst = pages.screen_list()
    assert [s.page for s in lst].count("todos") == 2 and [s.page for s in lst].count("memos") == 2
    for i in range(len(lst)):
        r = pages.render_screen(i, st)
        assert len(render.frame_bytes(r.image)) == 15000
        assert (r.clock_rect is not None) == (r.page == "home")
    for img in (screens.render_voice(render.VoiceView(transcript="很长" * 40, reply="回复" * 60,
                                                      changes=[f"+ x{i}" for i in range(10)]), st),
                screens.render_alarm("提醒" * 30, clock.now(), "todo", st)):
        assert len(render.frame_bytes(img)) == 15000
    assert len(render.patch_bytes("listening")) == 400 * 64 // 8


def test_clock_glyph_pack_matches_server_clock():
    pack = render.glyph_pack()
    assert pack[:4] == b"GLY1"
    count, height, x, y, w, h = struct.unpack_from("<BHHHHH", pack, 4)
    assert (x, y, w, h) == render.CLOCK_RECT and x % 8 == 0 and w % 8 == 0
    off = 4 + struct.calcsize("<BHHHHH")
    glyphs = {}
    for _ in range(count):
        ch, gw = struct.unpack_from("<BB", pack, off)
        off += 2
        n = (gw + 7) // 8 * height
        glyphs[chr(ch)] = (gw, pack[off:off + n])
        off += n
    assert off == len(pack) and set("0123456789:") <= set(glyphs)
    # 用字模包在设备上拼出来的 12:34 与后端画的完全一致
    img, _ = render.new_canvas()
    render.draw_clock(img, "12:34")
    server_rect = img.crop((x, y, x + w, y + h)).tobytes("raw", "1")
    stride = w // 8
    dev = bytearray(b"\xff" * (stride * h))
    cx = 0
    for ch in "12:34":
        gw, bits = glyphs[ch]
        gstride = (gw + 7) // 8
        for row in range(h):
            for col in range(gw):
                if not (bits[row * gstride + col // 8] >> (7 - col % 8)) & 1:
                    px = cx + col
                    dev[row * stride + px // 8] &= ~(1 << (7 - px % 8)) & 0xFF
        cx += gw
    assert bytes(dev) == server_rect


def test_wav_roundtrip_and_silence():
    x = sine(16000, 440, 0.5)
    y, rate = audio.read_wav(audio.build_wav(x, 16000))
    assert rate == 16000 and np.array_equal(x, y)
    assert audio.rms_dbfs(np.zeros(1000, dtype=np.int16)) < -100
    assert audio.rms_dbfs(x) > -15
