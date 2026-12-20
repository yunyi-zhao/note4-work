#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>

#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

class AudioCodec;
class ZectrixBoard;

// 录音（按住圆键时，16 kHz 单声道，存在 PSRAM）和放音（服务器返回的回复语音）。
class Voice {
public:
    bool Init(ZectrixBoard* board);
    bool ready() const { return codec_ != nullptr; }

    void Beep(int freq_hz, int ms);
    bool StartRecording();
    // 停止录音，返回录到的样本数
    size_t StopRecording();
    bool recording() const { return recording_; }

    // 把录音打包成 WAV（44 字节头 + PCM），返回 PSRAM 指针，调用方 heap_caps_free
    uint8_t* BuildWav(size_t* out_len) const;

    // 后台播放 s16le PCM；接管 pcm 的所有权（heap_caps_malloc 分配），播完自动释放
    void PlayAsync(int16_t* pcm, size_t samples) { PlayAsync(pcm, samples, gen_); }
    // gen：开始取这段音频时的 generation()。取的过程中有人插话（StopPlayback）或者正在录音，就不放了
    void PlayAsync(int16_t* pcm, size_t samples, uint32_t gen);
    bool playing() const { return playing_; }
    void WaitPlayback(TickType_t timeout);
    // 马上停掉正在放的回复（按圆键插话），最多等几十毫秒；在这之前开始取、之后才取到的音频也不再播放
    void StopPlayback();
    uint32_t generation() const { return gen_.load(); }

    void Shutdown();

private:
    static void RecordTaskEntry(void* arg);
    void RecordTask();
    static void PlayTaskEntry(void* arg);
    void Write(const int16_t* pcm, size_t samples, bool abortable = false);

    ZectrixBoard* board_ = nullptr;
    AudioCodec* codec_ = nullptr;
    int16_t* buf_ = nullptr;
    size_t cap_ = 0;
    volatile size_t len_ = 0;
    volatile bool recording_ = false;
    TaskHandle_t rec_task_ = nullptr;
    SemaphoreHandle_t rec_done_ = nullptr;
    SemaphoreHandle_t out_lock_ = nullptr;
    volatile bool playing_ = false;
    volatile bool abort_ = false;
    std::atomic<uint32_t> gen_{0};  // 每次 StopPlayback 加一：之前开始取的音频都作废
    int16_t* play_pcm_ = nullptr;
    size_t play_samples_ = 0;
    uint32_t play_gen_ = 0;
};
