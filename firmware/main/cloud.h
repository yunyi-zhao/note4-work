#pragma once

#include <cstddef>
#include <cstdint>
#include <string>

#include "esp_http_client.h"
#include "net.h"

// 电脑不在线时直接连 DeepSeek（HTTPS，根证书用 ESP-IDF 自带的证书包）：语音识别、AI、语音合成。
// 一个对象一条 keep-alive 连接：同一句话的识别、理解、合成只握一次手。接口和格式见后端 app/deepseek.py、app/offline.py。
class Cloud {
public:
    Cloud(const std::string& host, const std::string& key);
    ~Cloud();
    Cloud(const Cloud&) = delete;
    Cloud& operator=(const Cloud&) = delete;

    // WAV → 文字（multipart 上传）
    bool Asr(const std::string& path, const uint8_t* wav, size_t len, std::string* text);
    // AI：POST 到 DeepSeek 的 Anthropic 兼容接口（和后端用的 Anthropic SDK 一样带 x-api-key、anthropic-version）
    bool Messages(const std::string& path, const std::string& json, HttpResult* out, int timeout_ms);
    // 文字 → 16 kHz s16le 单声道（PSRAM，调用方 heap_caps_free）。DeepSeek 给的是 24 kHz，这里重采样
    bool Tts(const std::string& path, const std::string& text, const std::string& voice, int16_t** pcm,
             size_t* samples);
    // 上一次失败的原因（中文，可以显示、朗读）
    const std::string& error() const { return error_; }

private:
    // anthropic=true：Anthropic 兼容接口的认证头；否则 Authorization: Bearer（语音识别、合成）
    bool Request(const std::string& path, const char* content_type, const uint8_t* body, size_t len,
                 HttpResult* out, int timeout_ms, bool anthropic = false);
    static esp_err_t OnEvent(esp_http_client_event_t* evt);

    std::string host_;
    std::string key_;
    std::string auth_;
    std::string error_;
    esp_http_client_handle_t client_ = nullptr;
    HttpResult* sink_ = nullptr;
    size_t cap_ = 0;
    bool oom_ = false;
};
