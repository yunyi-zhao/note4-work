#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

class RtcPcf8563;

// 本地走时：系统时间（UTC）+ POSIX 时区串（服务器给，自动夏令时）。
// 每次和服务器通信都用 X-Time 校时；冷启动（断电后）先从 PCF8563 读时间（它靠电池一直走）。
class TimeKeeper {
public:
    void ApplyTz(const char* posix_tz);
    bool Valid() const;                         // 系统时间是否可信（年份 ≥ 2025）
    int64_t Now() const;                        // epoch 秒
    void SyncFromServer(int64_t epoch, RtcPcf8563* rtc);
    bool LoadFromRtc(RtcPcf8563* rtc);
    std::string ClockText(bool h24, int64_t t) const;  // "07:05" / "7:05"
    int64_t NextTick(int step_min) const;       // 下一个整 step 分钟的 epoch
    int64_t NextMidnight() const;               // 下一个本地零点 + 5 秒
};

// 首页大号时钟字模（服务器 /api/device/glyphs 下发，存在 storage 分区）。
// 拼字规则和服务器 render.draw_clock 一样：区域先清白，从左往右贴字模。
class Glyphs {
public:
    bool Load(const uint8_t* pack, size_t len);
    bool ready() const { return ready_; }
    int x() const { return x_; }
    int y() const { return y_; }
    int w() const { return w_; }
    int h() const { return h_; }
    size_t RectBytes() const { return static_cast<size_t>(w_ / 8) * h_; }
    // 把 text 画进 out（w/8 × h 字节，1=白）
    void Render(const std::string& text, uint8_t* out) const;

private:
    struct Glyph {
        char ch;
        int width;
        size_t offset;
    };
    std::vector<uint8_t> data_;
    std::vector<Glyph> glyphs_;
    int height_ = 0, x_ = 0, y_ = 0, w_ = 0, h_ = 0;
    bool ready_ = false;
};
