#pragma once

#include <cstddef>
#include <cstdint>

#include "esp_err.h"
#include "zectrix_epd.h"

// 管理墨水屏：记住屏上当前画面，新画面到来时算出变化区域，决定局刷还是全刷。
class Display {
public:
    static constexpr int kW = ZECTRIX_EPD_PANEL_WIDTH;
    static constexpr int kH = ZECTRIX_EPD_PANEL_HEIGHT;
    static constexpr size_t kFrameBytes = ZECTRIX_EPD_1BPP_FRAME_BYTES;

    // 区域整个在屏幕里、x 和宽度 8 对齐、不是空的。后端（或冒充后端的人）给的坐标都要先过这一关
    static constexpr bool RectOk(int x, int y, int w, int h) {
        return x >= 0 && y >= 0 && w > 0 && h > 0 && x % 8 == 0 && w % 8 == 0 && w <= kW - x && h <= kH - y;
    }

    esp_err_t Init();
    bool HasBase() const { return valid_; }

    // 显示整帧。没有基准、强制全刷、变化面积过大或局刷次数到了时全刷，否则只局刷变化的矩形。
    esp_err_t Show(const uint8_t* frame, bool force_full = false);
    // 盖一块位图（宽度须为 8 的倍数，x 须 8 对齐），只局刷这一块；没有基准时什么都不做。
    esp_err_t ShowPatch(const uint8_t* bits, int x, int y, int w, int h);
    // 屏幕上已经是这帧（深睡前显示的），只更新内存里的基准，不刷新。
    void SetBase(const uint8_t* frame);
    void PowerOff();
    bool last_was_full() const { return last_full_; }

private:
    esp_err_t Full(const uint8_t* frame);
    esp_err_t Partial(const uint8_t* frame, int byte_x0, int byte_x1, int y0, int y1);

    zectrix_epd_handle_t epd_ = nullptr;
    uint8_t* cur_ = nullptr;
    uint8_t* scratch_ = nullptr;
    uint8_t* merged_ = nullptr;
    bool valid_ = false;
    bool last_full_ = false;
    int partials_ = 0;
};
