#include "voice.h"

#include <cmath>
#include <cstring>
#include <vector>

#include "audio_codec.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "fridge_config.h"
#include "zectrix_board.h"

namespace {
constexpr char kTag[] = "voice";
constexpr size_t kChunk = 320;  // 20 ms
constexpr int kVolume = 85;

void PutLe16(uint8_t* p, uint16_t v) { p[0] = v & 0xFF; p[1] = v >> 8; }
void PutLe32(uint8_t* p, uint32_t v) { for (int i = 0; i < 4; ++i) p[i] = (v >> (8 * i)) & 0xFF; }
}  // namespace

bool Voice::Init(ZectrixBoard* board) {
    board_ = board;
    cap_ = static_cast<size_t>(FRIDGE_AUDIO_RATE) * FRIDGE_MAX_RECORD_S;
    buf_ = static_cast<int16_t*>(heap_caps_malloc(cap_ * sizeof(int16_t), MALLOC_CAP_SPIRAM));
    rec_done_ = xSemaphoreCreateBinary();
    out_lock_ = xSemaphoreCreateMutex();
    if (buf_ == nullptr || rec_done_ == nullptr || out_lock_ == nullptr) {
        ESP_LOGE(kTag, "out of memory");
        return false;
    }
    codec_ = board_->PrepareAudio();  // 打开 ES8311（16 kHz 全双工）
    if (codec_ == nullptr || !codec_->valid()) {
        ESP_LOGE(kTag, "audio codec unavailable");
        codec_ = nullptr;
        return false;
    }
    codec_->SetOutputVolume(kVolume);
    codec_->EnableOutput(false);  // 功放平时关着，免得底噪
    codec_->EnableInput(true);
    xTaskCreatePinnedToCore(RecordTaskEntry, "rec", 4096, this, 7, &rec_task_, 1);
    return true;
}

void Voice::Write(const int16_t* pcm, size_t samples, bool abortable) {
    std::vector<int16_t> chunk(512);  // 32 ms 一块：插话时最多再响这么久
    size_t off = 0;
    while (off < samples && !(abortable && abort_)) {
        const size_t n = std::min(chunk.size(), samples - off);
        chunk.resize(n);
        std::memcpy(chunk.data(), pcm + off, n * sizeof(int16_t));
        codec_->OutputData(chunk);
        off += n;
    }
    // 把 DMA 里剩下的（约 90 ms）推出去，再关功放
    std::vector<int16_t> silence(1600, 0);
    codec_->OutputData(silence);
}

void Voice::Beep(int freq_hz, int ms) {
    if (!codec_ || !FRIDGE_SPEAKER) return;  // 静音固件：不嘀
    xSemaphoreTake(out_lock_, portMAX_DELAY);
    const size_t n = static_cast<size_t>(FRIDGE_AUDIO_RATE) * ms / 1000;
    std::vector<int16_t> tone(n);
    for (size_t i = 0; i < n; ++i) {
        const float t = static_cast<float>(i) / FRIDGE_AUDIO_RATE;
        const float env = std::min(1.0f, std::min(t, static_cast<float>(n - i) / FRIDGE_AUDIO_RATE) / 0.008f);
        tone[i] = static_cast<int16_t>(std::sin(2.0f * 3.14159265f * freq_hz * t) * env * 9000);
    }
    codec_->EnableOutput(true);
    Write(tone.data(), tone.size());
    codec_->EnableOutput(false);
    xSemaphoreGive(out_lock_);
}

bool Voice::StartRecording() {
    if (!codec_ || recording_) return false;
    len_ = 0;
    recording_ = true;
    xTaskNotifyGive(rec_task_);
    return true;
}

size_t Voice::StopRecording() {
    if (!recording_) return len_;
    recording_ = false;
    xSemaphoreTake(rec_done_, pdMS_TO_TICKS(500));
    return len_;
}

void Voice::RecordTaskEntry(void* arg) { static_cast<Voice*>(arg)->RecordTask(); }

void Voice::RecordTask() {
    std::vector<int16_t> chunk(kChunk);
    while (true) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        // 丢掉开头 60 ms：提示音的尾巴和 ADC 刚恢复时的噪声
        for (int i = 0; i < 3; ++i) codec_->InputData(chunk);
        while (recording_ && len_ + kChunk <= cap_) {
            if (!codec_->InputData(chunk)) {
                vTaskDelay(1);
                continue;
            }
            std::memcpy(buf_ + len_, chunk.data(), kChunk * sizeof(int16_t));
            len_ += kChunk;
        }
        recording_ = false;
        xSemaphoreGive(rec_done_);
    }
}

uint8_t* Voice::BuildWav(size_t* out_len) const {
    const size_t pcm_bytes = len_ * sizeof(int16_t);
    auto* wav = static_cast<uint8_t*>(heap_caps_malloc(44 + pcm_bytes, MALLOC_CAP_SPIRAM));
    if (wav == nullptr) return nullptr;
    std::memcpy(wav, "RIFF", 4);
    PutLe32(wav + 4, 36 + pcm_bytes);
    std::memcpy(wav + 8, "WAVEfmt ", 8);
    PutLe32(wav + 16, 16);
    PutLe16(wav + 20, 1);  // PCM
    PutLe16(wav + 22, 1);  // mono
    PutLe32(wav + 24, FRIDGE_AUDIO_RATE);
    PutLe32(wav + 28, FRIDGE_AUDIO_RATE * 2);
    PutLe16(wav + 32, 2);
    PutLe16(wav + 34, 16);
    std::memcpy(wav + 36, "data", 4);
    PutLe32(wav + 40, pcm_bytes);
    std::memcpy(wav + 44, buf_, pcm_bytes);
    *out_len = 44 + pcm_bytes;
    return wav;
}

void Voice::PlayTaskEntry(void* arg) {
    auto* self = static_cast<Voice*>(arg);
    xSemaphoreTake(self->out_lock_, portMAX_DELAY);  // 插话的提示音正占着喇叭时，在这里等
    if (self->play_gen_ == self->gen_ && !self->recording_) {  // 等的时候有人插话了就不放
        self->codec_->EnableOutput(true);
        self->Write(self->play_pcm_, self->play_samples_, /*abortable=*/true);
        self->codec_->EnableOutput(false);
    }
    heap_caps_free(self->play_pcm_);
    self->play_pcm_ = nullptr;
    self->playing_ = false;
    xSemaphoreGive(self->out_lock_);
    vTaskDelete(nullptr);
}

void Voice::PlayAsync(int16_t* pcm, size_t samples, uint32_t gen) {
    if (!FRIDGE_SPEAKER || !codec_ || pcm == nullptr || samples == 0 || gen != gen_ || recording_) {  // 静音固件：什么都不放
        heap_caps_free(pcm);
        return;
    }
    WaitPlayback(pdMS_TO_TICKS(30000));
    if (gen != gen_ || recording_) {  // 等前一段放完的时候有人插话了
        heap_caps_free(pcm);
        return;
    }
    abort_ = false;
    play_gen_ = gen;
    play_pcm_ = pcm;
    play_samples_ = samples;
    playing_ = true;
    if (xTaskCreatePinnedToCore(PlayTaskEntry, "play", 4096, this, 6, nullptr, 1) != pdPASS) {
        heap_caps_free(pcm);
        play_pcm_ = nullptr;
        playing_ = false;
    }
}

void Voice::WaitPlayback(TickType_t timeout) {
    const TickType_t start = xTaskGetTickCount();
    while (playing_ && xTaskGetTickCount() - start < timeout) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

void Voice::StopPlayback() {
    ++gen_;
    if (!playing_) return;
    abort_ = true;
    WaitPlayback(pdMS_TO_TICKS(500));  // 播放任务每 32 ms 看一次 abort_，再推 100 ms 静音清掉 DMA
    abort_ = false;
}

void Voice::Shutdown() {
    if (!codec_) return;
    WaitPlayback(pdMS_TO_TICKS(10000));
    if (recording_) StopRecording();
    codec_->EnableOutput(false);
    codec_->EnableInput(false);
}
