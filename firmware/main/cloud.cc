#include "cloud.h"

#include <algorithm>
#include <cctype>
#include <cstring>

#include "cJSON.h"
#include "esp_crt_bundle.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_timer.h"

namespace {

constexpr char kTag[] = "cloud";
constexpr char kBoundary[] = "----note4-offline-7f3a9c";

std::string Lower(const char* s) {
    std::string out(s);
    for (char& c : out) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    return out;
}

std::string Describe(int status) {
    switch (status) {
        case 401: return "DeepSeek key 不对，请在电脑上的设置里检查。";
        case 402: return "DeepSeek 账户余额不足。";
        case 413: return "录音太长了，请说短一点。";
        case 429: return "DeepSeek 请求太多，请等一下再试。";
        default: break;
    }
    char buf[64];
    std::snprintf(buf, sizeof(buf), "DeepSeek 出错了（%d），请再试一次。", status);
    return buf;
}

// 24 kHz → 16 kHz：先 [1 2 1]/4 平滑一下（压一点混叠），再每 3 个样本取 2 个（第二个取相邻两点的平均）
size_t Resample24to16(const int16_t* in, size_t n, int16_t* out) {
    auto at = [&](size_t i) -> int32_t {
        const int32_t a = in[i > 0 ? i - 1 : 0], b = in[i], c = in[i + 1 < n ? i + 1 : n - 1];
        return (a + 2 * b + c) / 4;
    };
    size_t o = 0;
    for (size_t i = 0; i + 1 < n; i += 3) {
        out[o++] = static_cast<int16_t>(at(i));
        out[o++] = static_cast<int16_t>((at(i + 1) + at(i + 2 < n ? i + 2 : n - 1)) / 2);
    }
    return o;
}

}  // namespace

Cloud::Cloud(const std::string& host, const std::string& key) : host_(host), key_(key), auth_("Bearer " + key) {}

Cloud::~Cloud() {
    if (client_ != nullptr) {
        esp_http_client_close(client_);
        esp_http_client_cleanup(client_);
    }
}

esp_err_t Cloud::OnEvent(esp_http_client_event_t* evt) {
    auto* self = static_cast<Cloud*>(evt->user_data);
    if (self == nullptr || self->sink_ == nullptr) return ESP_OK;
    HttpResult* out = self->sink_;
    if (evt->event_id == HTTP_EVENT_ON_HEADER && evt->header_key && evt->header_value) {
        out->headers[Lower(evt->header_key)] = evt->header_value;
    } else if (evt->event_id == HTTP_EVENT_ON_DATA && evt->data_len > 0 && !self->oom_) {
        const size_t need = out->len + static_cast<size_t>(evt->data_len) + 1;
        if (need > self->cap_) {
            size_t cap = std::max<size_t>(self->cap_ ? self->cap_ * 2 : 16384, need);
            auto* bigger = static_cast<uint8_t*>(heap_caps_realloc(out->body, cap, MALLOC_CAP_SPIRAM));
            if (bigger == nullptr) {
                self->oom_ = true;
                return ESP_OK;
            }
            out->body = bigger;
            self->cap_ = cap;
        }
        std::memcpy(out->body + out->len, evt->data, evt->data_len);
        out->len += static_cast<size_t>(evt->data_len);
        out->body[out->len] = 0;
    }
    return ESP_OK;
}

bool Cloud::Request(const std::string& path, const char* content_type, const uint8_t* body, size_t len,
                    HttpResult* out, int timeout_ms, bool anthropic) {
    out->Reset();
    error_.clear();
    const std::string url = "https://" + host_ + path;
    if (client_ == nullptr) {
        esp_http_client_config_t cfg = {};
        cfg.url = url.c_str();
        cfg.timeout_ms = timeout_ms;
        cfg.event_handler = OnEvent;
        cfg.user_data = this;
        cfg.buffer_size = 4096;
        cfg.buffer_size_tx = 2048;
        cfg.keep_alive_enable = true;
        cfg.crt_bundle_attach = esp_crt_bundle_attach;
        client_ = esp_http_client_init(&cfg);
        if (client_ == nullptr) {
            error_ = "设备内存不够，请再试一次。";
            return false;
        }
    } else {
        esp_http_client_set_url(client_, url.c_str());
        esp_http_client_set_timeout_ms(client_, timeout_ms);
    }
    esp_http_client_set_method(client_, HTTP_METHOD_POST);
    if (anthropic) {
        esp_http_client_delete_header(client_, "Authorization");
        esp_http_client_set_header(client_, "x-api-key", key_.c_str());
        esp_http_client_set_header(client_, "anthropic-version", "2023-06-01");
    } else {
        esp_http_client_delete_header(client_, "x-api-key");
        esp_http_client_delete_header(client_, "anthropic-version");
        esp_http_client_set_header(client_, "Authorization", auth_.c_str());
    }
    esp_http_client_set_header(client_, "Content-Type", content_type);
    esp_http_client_set_post_field(client_, reinterpret_cast<const char*>(body), static_cast<int>(len));
    sink_ = out;
    cap_ = 0;
    oom_ = false;
    const int64_t t0 = esp_timer_get_time();
    esp_err_t err = esp_http_client_perform(client_);
    sink_ = nullptr;
    out->status = err == ESP_OK ? esp_http_client_get_status_code(client_) : 0;
    ESP_LOGI(kTag, "POST %s -> %d (%u bytes, %lld ms)", path.c_str(), out->status, static_cast<unsigned>(out->len),
             static_cast<long long>((esp_timer_get_time() - t0) / 1000));
    if (err != ESP_OK || oom_) {
        ESP_LOGW(kTag, "POST %s failed: %s", path.c_str(), oom_ ? "out of memory" : esp_err_to_name(err));
        esp_http_client_close(client_);  // 连接可能坏了，下次重连
        error_ = oom_ ? "回复太大，设备内存不够。" : "连不上 DeepSeek，看看 Wi-Fi 能不能上网。";
        return false;
    }
    if (out->status != 200) {
        error_ = Describe(out->status);
        if (out->body) ESP_LOGW(kTag, "%.*s", static_cast<int>(std::min<size_t>(out->len, 300)), out->body);
        return false;
    }
    return true;
}

bool Cloud::Asr(const std::string& path, const uint8_t* wav, size_t len, std::string* text) {
    text->clear();
    char head[256];
    const int hn = std::snprintf(head, sizeof(head),
                                 "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"speech.wav\"\r\n"
                                 "Content-Type: audio/wav\r\n\r\n", kBoundary);
    char tail[64];
    const int tn = std::snprintf(tail, sizeof(tail), "\r\n--%s--\r\n", kBoundary);
    const size_t total = static_cast<size_t>(hn) + len + static_cast<size_t>(tn);
    auto* body = static_cast<uint8_t*>(heap_caps_malloc(total, MALLOC_CAP_SPIRAM));
    if (body == nullptr) {
        error_ = "设备内存不够，请再试一次。";
        return false;
    }
    std::memcpy(body, head, hn);
    std::memcpy(body + hn, wav, len);
    std::memcpy(body + hn + len, tail, tn);
    char ctype[96];
    std::snprintf(ctype, sizeof(ctype), "multipart/form-data; boundary=%s", kBoundary);
    HttpResult r;
    const bool ok = Request(path, ctype, body, total, &r, 30000);
    heap_caps_free(body);
    if (!ok) return false;
    cJSON* root = cJSON_Parse(reinterpret_cast<const char*>(r.body));
    const cJSON* t = root ? cJSON_GetObjectItem(root, "text") : nullptr;
    if (cJSON_IsString(t)) *text = t->valuestring;
    cJSON_Delete(root);
    // 去掉首尾空白
    while (!text->empty() && std::isspace(static_cast<unsigned char>(text->back()))) text->pop_back();
    size_t start = 0;
    while (start < text->size() && std::isspace(static_cast<unsigned char>((*text)[start]))) ++start;
    text->erase(0, start);
    return true;
}

bool Cloud::Messages(const std::string& path, const std::string& json, HttpResult* out, int timeout_ms) {
    return Request(path, "application/json", reinterpret_cast<const uint8_t*>(json.data()), json.size(), out,
                   timeout_ms, /*anthropic=*/true);
}

bool Cloud::Tts(const std::string& path, const std::string& text, const std::string& voice, int16_t** pcm,
                size_t* samples) {
    *pcm = nullptr;
    *samples = 0;
    cJSON* req = cJSON_CreateObject();
    cJSON_AddStringToObject(req, "text", text.c_str());
    cJSON_AddStringToObject(req, "voice_id", voice.c_str());
    cJSON_AddStringToObject(req, "format", "pcm");
    cJSON_AddBoolToObject(req, "filter_markdown", true);
    char* body = cJSON_PrintUnformatted(req);
    cJSON_Delete(req);
    if (body == nullptr) return false;
    HttpResult r;
    const bool ok = Request(path, "application/json", reinterpret_cast<const uint8_t*>(body), std::strlen(body), &r,
                            30000);
    cJSON_free(body);
    if (!ok) return false;
    const size_t in = r.len / 2;
    if (in < 2) {
        error_ = "语音合成返回了空音频。";
        return false;
    }
    auto* out = static_cast<int16_t*>(heap_caps_malloc((in * 2 / 3 + 2) * sizeof(int16_t), MALLOC_CAP_SPIRAM));
    if (out == nullptr) return false;
    *samples = Resample24to16(reinterpret_cast<const int16_t*>(r.body), in, out);
    *pcm = out;
    return true;
}
