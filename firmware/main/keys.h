#pragma once

#include <atomic>
#include <cstdint>

#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"

enum class KeyEvent : uint8_t {
    kOkDown,    // 圆键（GPIO0）按下
    kOkUp,      // 圆键松开，held_ms 为按住时长
    kUp,        // 上键按下
    kDown,      // 下键按下
    kDownLong,  // 下键按住 3 秒（关机）
    kUpLong,    // 上键按住 3 秒（配网）
};

struct KeyMsg {
    KeyEvent event;
    uint32_t held_ms;
};

// 10 ms 轮询三个按键（外部上拉，低电平按下，板上已有 RC 消抖，软件再消抖 30 ms）。
class Keys {
public:
    // ok_down_at_boot：圆键把设备从深睡唤醒且仍按着，立即发出 kOkDown（开始录音）。
    // 开机时已按着的下键（就是开机键）要先松开一次才生效，避免开机即关机。
    void Start(bool ok_down_at_boot);
    bool Wait(KeyMsg* msg, TickType_t timeout);
    bool Pending() const;  // 有没排队等处理的按键
    // 按事件流算的圆键状态：发出 kOkDown 后为 true，发出 kOkUp 后为 false。主循环处理排队的旧事件时，
    // 拿它判断这个事件过时了没有（按下事件处理时已经松开 → 旧的；松开事件处理时又按着 → 旧的）。
    bool OkHeld() const { return ok_held_.load(); }
    static bool OkPressed();
    static bool DownPressed();
    static bool AnyPressed();

private:
    static void TaskEntry(void* arg);
    void Task(bool ok_down_at_boot);

    QueueHandle_t queue_ = nullptr;
    bool ok_down_at_boot_ = false;
    std::atomic<bool> ok_held_{false};
};
