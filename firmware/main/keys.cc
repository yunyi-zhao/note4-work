#include "keys.h"

#include <array>

#include "driver/gpio.h"
#include "esp_timer.h"
#include "zectrix_board_config.h"

namespace {

constexpr int kPollMs = 10;
constexpr int kDebounceMs = 30;
constexpr int kDownLongMs = 3000;
constexpr int kUpLongMs = 3000;

struct Btn {
    gpio_num_t gpio;
    int stable = 1;       // 1 = 松开
    int sampled = 1;
    int64_t sampled_at = 0;
    int64_t pressed_at = 0;
    bool armed = true;
    bool long_sent = false;
};

int64_t NowMs() { return esp_timer_get_time() / 1000; }

}  // namespace

bool Keys::OkPressed() { return gpio_get_level(ZECTRIX_BUTTON_OK) == 0; }
bool Keys::DownPressed() { return gpio_get_level(ZECTRIX_BUTTON_DOWN) == 0; }
bool Keys::AnyPressed() {
    return OkPressed() || DownPressed() || gpio_get_level(ZECTRIX_BUTTON_UP) == 0;
}

void Keys::Start(bool ok_down_at_boot) {
    queue_ = xQueueCreate(16, sizeof(KeyMsg));
    ok_down_at_boot_ = ok_down_at_boot;
    xTaskCreate(TaskEntry, "keys", 3072, this, 6, nullptr);
}

bool Keys::Wait(KeyMsg* msg, TickType_t timeout) {
    return queue_ != nullptr && xQueueReceive(queue_, msg, timeout) == pdTRUE;
}

bool Keys::Pending() const { return queue_ != nullptr && uxQueueMessagesWaiting(queue_) > 0; }

void Keys::TaskEntry(void* arg) {
    auto* self = static_cast<Keys*>(arg);
    self->Task(self->ok_down_at_boot_);
}

void Keys::Task(bool ok_down_at_boot) {
    // 按键引脚已由 ZectrixBoard::Init 配置为带上拉的输入
    std::array<Btn, 3> b = {Btn{ZECTRIX_BUTTON_OK}, Btn{ZECTRIX_BUTTON_UP}, Btn{ZECTRIX_BUTTON_DOWN}};
    const int64_t start = NowMs();
    for (auto& x : b) {
        x.stable = x.sampled = gpio_get_level(x.gpio);
        x.sampled_at = start;
    }
    Btn& ok = b[0];
    Btn& up = b[1];
    Btn& down = b[2];
    if (ok.stable == 0) {
        if (ok_down_at_boot) {
            ok.pressed_at = start;
            ok_held_ = true;
            KeyMsg m{KeyEvent::kOkDown, 0};
            xQueueSend(queue_, &m, 0);
        } else {
            ok.armed = false;
        }
    }
    up.armed = up.stable != 0;
    down.armed = down.stable != 0;

    while (true) {
        const int64_t now = NowMs();
        for (auto& x : b) {
            const int level = gpio_get_level(x.gpio);
            if (level != x.sampled) {
                x.sampled = level;
                x.sampled_at = now;
            }
            if (level == x.stable || now - x.sampled_at < kDebounceMs) {
                continue;
            }
            x.stable = level;
            if (level == 0) {  // 按下
                if (!x.armed) continue;
                x.pressed_at = now;
                x.long_sent = false;
                KeyMsg m{};
                if (&x == &ok) {
                    m.event = KeyEvent::kOkDown;
                    ok_held_ = true;
                }
                else if (&x == &up) m.event = KeyEvent::kUp;
                else m.event = KeyEvent::kDown;
                xQueueSend(queue_, &m, 0);
            } else {  // 松开
                if (!x.armed) {
                    x.armed = true;
                    continue;
                }
                if (&x == &ok) {
                    ok_held_ = false;
                    KeyMsg m{KeyEvent::kOkUp, static_cast<uint32_t>(now - x.pressed_at)};
                    xQueueSend(queue_, &m, 0);
                }
            }
        }
        if (down.armed && down.stable == 0 && !down.long_sent && now - down.pressed_at >= kDownLongMs) {
            down.long_sent = true;
            KeyMsg m{KeyEvent::kDownLong, static_cast<uint32_t>(now - down.pressed_at)};
            xQueueSend(queue_, &m, 0);
        }
        if (up.armed && up.stable == 0 && !up.long_sent && now - up.pressed_at >= kUpLongMs) {
            up.long_sent = true;
            KeyMsg m{KeyEvent::kUpLong, static_cast<uint32_t>(now - up.pressed_at)};
            xQueueSend(queue_, &m, 0);
        }
        vTaskDelay(pdMS_TO_TICKS(kPollMs));
    }
}
