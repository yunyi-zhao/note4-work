#include "timekeeper.h"

#include <cstdlib>
#include <cstring>
#include <ctime>
#include <sys/time.h>

#include "esp_log.h"
#include "rtc_pcf8563.h"

namespace {
constexpr char kTag[] = "time";
constexpr int64_t kMinValid = 1735689600;  // 2025-01-01

// 公历日期 ↔ 天数（与时区无关，用来在 RTC 里存 UTC）
int64_t DaysFromCivil(int y, unsigned m, unsigned d) {
    y -= m <= 2;
    const int64_t era = (y >= 0 ? y : y - 399) / 400;
    const unsigned yoe = static_cast<unsigned>(y - era * 400);
    const unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + static_cast<int64_t>(doe) - 719468;
}

uint16_t Le16(const uint8_t* p) { return static_cast<uint16_t>(p[0] | (p[1] << 8)); }
}  // namespace

// ---------------------------------------------------------------- TimeKeeper

void TimeKeeper::ApplyTz(const char* posix_tz) {
    if (posix_tz == nullptr || posix_tz[0] == 0) return;
    setenv("TZ", posix_tz, 1);
    tzset();
}

int64_t TimeKeeper::Now() const { return static_cast<int64_t>(time(nullptr)); }

bool TimeKeeper::Valid() const { return Now() >= kMinValid; }

void TimeKeeper::SyncFromServer(int64_t epoch, RtcPcf8563* rtc) {
    if (epoch < kMinValid) return;
    const int64_t diff = epoch - Now();
    if (diff > 1 || diff < -1) {
        timeval tv = {static_cast<time_t>(epoch), 0};
        settimeofday(&tv, nullptr);
        ESP_LOGI(kTag, "clock adjusted by %lld s", static_cast<long long>(diff));
        if (rtc != nullptr) {
            const time_t t = static_cast<time_t>(epoch);
            tm utc = {};
            gmtime_r(&t, &utc);
            rtc->SetTime(utc);  // RTC 里存 UTC
        }
    }
}

bool TimeKeeper::LoadFromRtc(RtcPcf8563* rtc) {
    if (rtc == nullptr) return false;
    tm utc = {};
    if (!rtc->GetTime(utc)) return false;
    const int64_t days = DaysFromCivil(utc.tm_year + 1900, utc.tm_mon + 1, utc.tm_mday);
    const int64_t epoch = days * 86400 + utc.tm_hour * 3600 + utc.tm_min * 60 + utc.tm_sec;
    if (epoch < kMinValid) return false;
    timeval tv = {static_cast<time_t>(epoch), 0};
    settimeofday(&tv, nullptr);
    ESP_LOGI(kTag, "time restored from RTC chip");
    return true;
}

std::string TimeKeeper::ClockText(bool h24, int64_t t) const {
    const time_t tt = static_cast<time_t>(t);
    tm lt = {};
    localtime_r(&tt, &lt);
    char buf[8];
    if (h24) {
        std::snprintf(buf, sizeof(buf), "%02d:%02d", lt.tm_hour, lt.tm_min);
    } else {
        const int h = lt.tm_hour % 12 == 0 ? 12 : lt.tm_hour % 12;
        std::snprintf(buf, sizeof(buf), "%d:%02d", h, lt.tm_min);
    }
    return buf;
}

int64_t TimeKeeper::NextTick(int step_min) const {
    if (step_min <= 0) step_min = 1;
    const int64_t now = Now();
    const time_t tt = static_cast<time_t>(now);
    tm lt = {};
    localtime_r(&tt, &lt);
    const int into = (lt.tm_min % step_min) * 60 + lt.tm_sec;
    return now - into + step_min * 60;
}

int64_t TimeKeeper::NextMidnight() const {
    const time_t tt = static_cast<time_t>(Now());
    tm lt = {};
    localtime_r(&tt, &lt);
    lt.tm_hour = 0;
    lt.tm_min = 0;
    lt.tm_sec = 5;
    lt.tm_mday += 1;
    lt.tm_isdst = -1;
    return static_cast<int64_t>(mktime(&lt));
}

// ---------------------------------------------------------------- Glyphs

bool Glyphs::Load(const uint8_t* pack, size_t len) {
    ready_ = false;
    glyphs_.clear();
    constexpr size_t kHead = 4 + 1 + 2 * 5;
    if (pack == nullptr || len < kHead || std::memcmp(pack, "GLY1", 4) != 0) return false;
    const int count = pack[4];
    height_ = Le16(pack + 5);
    x_ = Le16(pack + 7);
    y_ = Le16(pack + 9);
    w_ = Le16(pack + 11);
    h_ = Le16(pack + 13);
    // 时钟区域要整个在 400×300 的屏幕里（字模包来自后端、还会存进 Flash：越界的话每次开机都写坏内存）
    if (height_ != h_ || w_ <= 0 || h_ <= 0 || (x_ % 8) != 0 || (w_ % 8) != 0 || x_ + w_ > 400 || y_ + h_ > 300) {
        return false;
    }
    data_.assign(pack, pack + len);
    size_t off = kHead;
    for (int i = 0; i < count; ++i) {
        if (off + 2 > len) return false;
        Glyph g{static_cast<char>(pack[off]), pack[off + 1], off + 2};
        const size_t n = static_cast<size_t>((g.width + 7) / 8) * height_;
        if (g.offset + n > len) return false;
        glyphs_.push_back(g);
        off = g.offset + n;
    }
    ready_ = !glyphs_.empty();
    return ready_;
}

void Glyphs::Render(const std::string& text, uint8_t* out) const {
    const int stride = w_ / 8;
    std::memset(out, 0xFF, RectBytes());
    if (!ready_) return;
    int cx = 0;
    for (char ch : text) {
        const Glyph* g = nullptr;
        for (const auto& gg : glyphs_) {
            if (gg.ch == ch) {
                g = &gg;
                break;
            }
        }
        if (g == nullptr) continue;
        if (cx + g->width > w_) break;
        const int gstride = (g->width + 7) / 8;
        const uint8_t* bits = data_.data() + g->offset;
        for (int row = 0; row < h_; ++row) {
            for (int col = 0; col < g->width; ++col) {
                if (((bits[row * gstride + col / 8] >> (7 - col % 8)) & 1) == 0) {
                    const int px = cx + col;
                    out[row * stride + px / 8] &= static_cast<uint8_t>(~(1u << (7 - px % 8)));
                }
            }
        }
        cx += g->width;
    }
}
