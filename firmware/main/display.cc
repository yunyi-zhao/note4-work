#include "display.h"

#include <algorithm>
#include <cstring>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "fridge_config.h"

namespace {
constexpr char kTag[] = "display";
constexpr int kStride = Display::kW / 8;
// 变化面积超过整屏这个比例就直接全刷。官方 demo 对约 78% 屏幕的菜单区也用局刷，
// 残影靠每 FRIDGE_FULL_REFRESH_EVERY 次局刷补一次全刷来清，所以这里阈值放得很高，
// 翻页这种几乎整屏变化的操作也走局刷（快、不闪）。
constexpr float kFullRatio = 0.95f;
}  // namespace

esp_err_t Display::Init() {
    cur_ = static_cast<uint8_t*>(heap_caps_malloc(kFrameBytes, MALLOC_CAP_8BIT));
    scratch_ = static_cast<uint8_t*>(heap_caps_malloc(kFrameBytes, MALLOC_CAP_8BIT));
    merged_ = static_cast<uint8_t*>(heap_caps_malloc(kFrameBytes, MALLOC_CAP_8BIT));
    if (cur_ == nullptr || scratch_ == nullptr || merged_ == nullptr) return ESP_ERR_NO_MEM;
    std::memset(cur_, 0xFF, kFrameBytes);
    zectrix_epd_config_t cfg;
    zectrix_epd_get_default_config(&cfg);
    return zectrix_epd_new(&cfg, &epd_);
}

void Display::SetBase(const uint8_t* frame) {
    std::memcpy(cur_, frame, kFrameBytes);
    if (zectrix_epd_set_base_1bpp(epd_, cur_, kFrameBytes) == ESP_OK) {
        valid_ = true;
        partials_ = 0;
    }
}

void Display::PowerOff() {
    if (epd_ != nullptr) zectrix_epd_power_off(epd_);
}

esp_err_t Display::Full(const uint8_t* frame) {
    esp_err_t err = zectrix_epd_power_on(epd_);
    if (err == ESP_OK) err = zectrix_epd_refresh_full_1bpp(epd_, frame, kFrameBytes);
    zectrix_epd_power_off(epd_);
    if (err == ESP_OK) {
        std::memcpy(cur_, frame, kFrameBytes);
        valid_ = true;
        partials_ = 0;
        last_full_ = true;
    } else {
        valid_ = false;
        ESP_LOGE(kTag, "full refresh failed: %s", esp_err_to_name(err));
    }
    return err;
}

esp_err_t Display::Partial(const uint8_t* frame, int bx0, int bx1, int y0, int y1) {
    const int wb = bx1 - bx0 + 1;
    const int h = y1 - y0 + 1;
    for (int r = 0; r < h; ++r) {
        std::memcpy(scratch_ + r * wb, frame + (y0 + r) * kStride + bx0, wb);
    }
    const zectrix_epd_rect_t rect = {bx0 * 8, y0, wb * 8, h};
    esp_err_t err = zectrix_epd_power_on(epd_);
    if (err == ESP_OK) {
        err = zectrix_epd_refresh_partial_1bpp(epd_, &rect, scratch_, static_cast<size_t>(wb * h));
    }
    zectrix_epd_power_off(epd_);
    if (err == ESP_OK) {
        for (int r = 0; r < h; ++r) {
            std::memcpy(cur_ + (y0 + r) * kStride + bx0, frame + (y0 + r) * kStride + bx0, wb);
        }
        ++partials_;
        last_full_ = false;
    } else {
        valid_ = false;  // 局刷失败后只能信任下一次全刷
        ESP_LOGE(kTag, "partial refresh failed: %s", esp_err_to_name(err));
    }
    return err;
}

esp_err_t Display::Show(const uint8_t* frame, bool force_full) {
    if (!valid_ || force_full || partials_ >= FRIDGE_FULL_REFRESH_EVERY) {
        return Full(frame);
    }
    int y0 = kH, y1 = -1, bx0 = kStride, bx1 = -1;
    for (int y = 0; y < kH; ++y) {
        const uint8_t* a = cur_ + y * kStride;
        const uint8_t* b = frame + y * kStride;
        if (std::memcmp(a, b, kStride) == 0) continue;
        y0 = std::min(y0, y);
        y1 = y;
        for (int x = 0; x < kStride; ++x) {
            if (a[x] != b[x]) {
                bx0 = std::min(bx0, x);
                bx1 = std::max(bx1, x);
            }
        }
    }
    if (y1 < 0) return ESP_OK;  // 画面没变
    const int area = (bx1 - bx0 + 1) * 8 * (y1 - y0 + 1);
    if (area > kFullRatio * kW * kH) return Full(frame);
    return Partial(frame, bx0, bx1, y0, y1);
}

esp_err_t Display::ShowPatch(const uint8_t* bits, int x, int y, int w, int h) {
    if (!valid_ || !RectOk(x, y, w, h)) {
        return ESP_ERR_INVALID_STATE;
    }
    // 先把补丁合到一份完整画面里，再按普通局刷处理
    std::memcpy(merged_, cur_, kFrameBytes);
    const int wb = w / 8;
    for (int r = 0; r < h; ++r) {
        std::memcpy(merged_ + (y + r) * kStride + x / 8, bits + r * wb, wb);
    }
    return Partial(merged_, x / 8, x / 8 + wb - 1, y, y + h - 1);
}
