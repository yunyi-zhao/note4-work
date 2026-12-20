#include "net.h"

#include <algorithm>
#include <cctype>
#include <cstring>
#include <initializer_list>

#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "fridge_config.h"
#include "lwip/ip4_addr.h"
#include "mdns.h"
#include "ota.h"
#include "pair.h"
#include "nvs.h"
#include "nvs_flash.h"

namespace {
constexpr char kTag[] = "net";
constexpr EventBits_t kConnected = BIT0;
constexpr int kMaxRetries = 8;

std::string Lower(std::string s) {
    std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) { return std::tolower(c); });
    return s;
}

struct Ctx {
    HttpResult* out;
};

esp_err_t OnHttpEvent(esp_http_client_event_t* evt) {
    auto* ctx = static_cast<Ctx*>(evt->user_data);
    if (evt->event_id == HTTP_EVENT_ON_HEADER && ctx && evt->header_key && evt->header_value) {
        ctx->out->headers[Lower(evt->header_key)] = evt->header_value;
    }
    return ESP_OK;
}
}  // namespace

// ---------------------------------------------------------------- HttpResult

HttpResult::~HttpResult() { Reset(); }

void HttpResult::Reset() {
    heap_caps_free(body);
    body = nullptr;
    len = 0;
    status = 0;
    headers.clear();
    connect_failed = false;
}

std::string HttpResult::Header(const char* key) const {
    auto it = headers.find(Lower(key));
    return it == headers.end() ? std::string() : it->second;
}

int HttpResult::HeaderInt(const char* key, int fallback) const {
    const std::string v = Header(key);
    if (v.empty()) return fallback;
    char* end = nullptr;
    const long n = std::strtol(v.c_str(), &end, 10);
    return end == v.c_str() ? fallback : static_cast<int>(n);
}

int64_t HttpResult::HeaderInt64(const char* key, int64_t fallback) const {
    const std::string v = Header(key);
    if (v.empty()) return fallback;
    char* end = nullptr;
    const long long n = std::strtoll(v.c_str(), &end, 10);
    return end == v.c_str() ? fallback : static_cast<int64_t>(n);
}

uint8_t* HttpResult::Release() {
    uint8_t* b = body;
    body = nullptr;
    len = 0;
    return b;
}

// ---------------------------------------------------------------- Wi-Fi

namespace {
constexpr char kWifiNs[] = "wifi";
constexpr int kTryNextAfter = 2;   // 有好几个账号时，这个账号重试几次就换
constexpr int kManualRetries = 1;  // 配网模式：失败后再试一次（偶发失败），还不行就报给手机
constexpr int kRetryCycleMs = 30000;  // 一圈都没连上：等这么久再来一圈

// 附近根本没有这个网络（关了 / 不在范围 / 只有 5 GHz）：重试也没用，有别的账号就直接换
bool NotFound(int reason) {
    return reason == WIFI_REASON_NO_AP_FOUND || reason == WIFI_REASON_NO_AP_FOUND_W_COMPATIBLE_SECURITY ||
           reason == WIFI_REASON_NO_AP_FOUND_IN_AUTHMODE_THRESHOLD || reason == WIFI_REASON_NO_AP_FOUND_IN_RSSI_THRESHOLD;
}

}  // namespace

void Net::OnWifiEvent(void* arg, const char* base, int32_t id, void* data) {
    auto* self = static_cast<Net*>(arg);
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        if (!self->manual_ && !self->creds_.empty()) esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        const int reason = static_cast<wifi_event_sta_disconnected_t*>(data)->reason;
        xEventGroupClearBits(self->events_, kConnected);
        if (self->stopping_) {
            // Stop() 主动断开：什么都不做
        } else if (self->manual_) {
            // 配网模式：自己断开的（换账号前）不算失败
            if (!self->manual_active_ || reason == WIFI_REASON_ASSOC_LEAVE) return;
            self->last_reason_ = reason;
            if (self->retries_ < kManualRetries) {
                ++self->retries_;
                esp_wifi_connect();
            } else {
                self->manual_active_ = false;
                self->wifi_failed_ = true;
                ESP_LOGW(kTag, "setup: connect to \"%s\" failed (reason %d)", self->manual_cred_.ssid.c_str(), reason);
            }
        } else if (self->using_hint_) {
            // 按上次的信道 / BSSID 没连上：清掉，改回普通扫描再试（不算重试次数）
            ESP_LOGW(kTag, "fast connect failed, falling back to full scan");
            self->using_hint_ = false;
            if (self->hint_ != nullptr) self->hint_->channel = 0;
            self->ApplyCred(self->creds_[self->cred_idx_], false);
            esp_wifi_connect();
        } else {
            // 没连上，或者连着连着断了（路由器关了 / 走远了）：同一个网络先重试几次，再换下一个
            self->last_reason_ = reason;
            const bool several = self->creds_.size() > 1;
            if (!(several && NotFound(reason)) && self->retries_ < (several ? kTryNextAfter : kMaxRetries)) {
                ++self->retries_;
                esp_wifi_connect();
            } else {
                self->NextCred(reason);
            }
        }
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        auto* ev = static_cast<ip_event_got_ip_t*>(data);
        ESP_LOGI(kTag, "got IP " IPSTR, IP2STR(&ev->ip_info.ip));
        wifi_ap_record_t ap = {};
        if (self->hint_ != nullptr && esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
            std::memcpy(self->hint_->bssid, ap.bssid, sizeof(ap.bssid));
            self->hint_->channel = ap.primary;
            std::snprintf(self->hint_->ssid, sizeof(self->hint_->ssid), "%s", reinterpret_cast<const char*>(ap.ssid));
        }
        self->retries_ = 0;
        self->failed_in_cycle_ = 0;
        self->wifi_failed_ = false;
        self->manual_active_ = false;
        if (self->retry_timer_ != nullptr) esp_timer_stop(self->retry_timer_);
        xEventGroupSetBits(self->events_, kConnected);
    }
}

// 当前网络放弃了：换下一个（转圈）。这一圈每个都放弃过了，就报连不上（界面据此提示配网），
// 过 kRetryCycleMs 从这一圈的第一个重新开始
void Net::NextCred(int reason) {
    const size_t n = creds_.size();
    retries_ = 0;
    if (++failed_in_cycle_ < n) {
        const size_t next = (cred_idx_ + 1) % n;
        ESP_LOGW(kTag, "\"%s\" failed (reason %d), trying \"%s\"", creds_[cred_idx_].ssid.c_str(), reason,
                 creds_[next].ssid.c_str());
        cred_idx_ = next;
        ApplyCred(creds_[cred_idx_], false);
        esp_wifi_connect();
        return;
    }
    failed_in_cycle_ = 0;
    wifi_failed_ = true;
    ESP_LOGW(kTag, "no Wi-Fi reachable (last \"%s\", reason %d), retrying in %d s", creds_[cred_idx_].ssid.c_str(),
             reason, kRetryCycleMs / 1000);
    if (retry_timer_ != nullptr) {
        esp_timer_stop(retry_timer_);
        esp_timer_start_once(retry_timer_, static_cast<uint64_t>(kRetryCycleMs) * 1000);
    }
}

void Net::OnRetryTimer(void* arg) {
    auto* self = static_cast<Net*>(arg);
    if (self->stopping_ || self->manual_ || self->creds_.empty() || self->Connected()) return;
    self->cred_idx_ = (self->cred_idx_ + 1) % self->creds_.size();  // 上一圈的最后一个的下一个 = 上一圈的第一个
    self->retries_ = 0;
    ESP_LOGI(kTag, "retrying Wi-Fi, starting with \"%s\"", self->creds_[self->cred_idx_].ssid.c_str());
    self->ApplyCred(self->creds_[self->cred_idx_], false);
    esp_wifi_connect();
}

namespace {
// NVS 里的第 i 个账号：0 号沿用老的键名 ssid / pass，后面是 ssid1 / pass1 …
std::string SlotKey(const char* base, int i) { return i == 0 ? std::string(base) : base + std::to_string(i); }

std::vector<WifiCred> ReadSaved() {
    std::vector<WifiCred> out;
    nvs_handle_t h;
    if (nvs_open(kWifiNs, NVS_READONLY, &h) != ESP_OK) return out;
    for (int i = 0; i < Net::kMaxSaved; ++i) {
        char ssid[33] = {};
        char pass[65] = {};
        size_t ns = sizeof(ssid);
        size_t np = sizeof(pass);
        if (nvs_get_str(h, SlotKey("ssid", i).c_str(), ssid, &ns) != ESP_OK || !ssid[0]) continue;
        if (nvs_get_str(h, SlotKey("pass", i).c_str(), pass, &np) != ESP_OK) pass[0] = 0;
        out.push_back({ssid, pass});
    }
    nvs_close(h);
    return out;
}
}  // namespace

void Net::LoadCredentials() {
    creds_ = ReadSaved();
    auto add = [this](const char* ssid, const char* pass) {
        if (ssid == nullptr || ssid[0] == 0) return;
        for (const auto& c : creds_) {
            if (c.ssid == ssid && c.pass == pass) return;  // NVS 里存的就是这个：不重复试
        }
        creds_.push_back({ssid, pass});
    };
    add(FRIDGE_WIFI_SSID, FRIDGE_WIFI_PASSWORD);
    for (const char* ssid : std::initializer_list<const char*> FRIDGE_WIFI_EXTRA_SSIDS) add(ssid, FRIDGE_WIFI_PASSWORD);
    std::string names;
    for (const auto& c : creds_) names += (names.empty() ? "\"" : ", \"") + c.ssid + "\"";
    ESP_LOGI(kTag, "known Wi-Fi: %s", names.c_str());
}

bool Net::SaveCredentials(const std::string& ssid, const std::string& pass) {
    std::vector<WifiCred> list = ReadSaved();
    list.erase(std::remove_if(list.begin(), list.end(), [&](const WifiCred& c) { return c.ssid == ssid; }), list.end());
    list.insert(list.begin(), WifiCred{ssid, pass});
    if (list.size() > static_cast<size_t>(kMaxSaved)) list.resize(kMaxSaved);
    nvs_handle_t h;
    if (nvs_open(kWifiNs, NVS_READWRITE, &h) != ESP_OK) return false;
    bool ok = true;
    for (int i = 0; i < kMaxSaved; ++i) {
        const std::string ks = SlotKey("ssid", i);
        const std::string kp = SlotKey("pass", i);
        if (i < static_cast<int>(list.size())) {
            ok = ok && nvs_set_str(h, ks.c_str(), list[i].ssid.c_str()) == ESP_OK &&
                 nvs_set_str(h, kp.c_str(), list[i].pass.c_str()) == ESP_OK;
        } else {
            nvs_erase_key(h, ks.c_str());
            nvs_erase_key(h, kp.c_str());
        }
    }
    ok = ok && nvs_commit(h) == ESP_OK;
    nvs_close(h);
    return ok;
}

std::vector<std::string> Net::SavedSsids() {
    std::vector<std::string> out;
    for (const auto& c : ReadSaved()) out.push_back(c.ssid);
    return out;
}

std::string Net::ssid() const {
    if (manual_ && !manual_cred_.ssid.empty()) return manual_cred_.ssid;
    return creds_.empty() ? std::string() : creds_[std::min(cred_idx_, creds_.size() - 1)].ssid;
}

void Net::ApplyCred(const WifiCred& c, bool use_hint) {
    wifi_config_t wc = {};
    std::strncpy(reinterpret_cast<char*>(wc.sta.ssid), c.ssid.c_str(), sizeof(wc.sta.ssid));
    std::strncpy(reinterpret_cast<char*>(wc.sta.password), c.pass.c_str(), sizeof(wc.sta.password));
    wc.sta.threshold.authmode = c.pass.empty() ? WIFI_AUTH_OPEN : WIFI_AUTH_WPA2_PSK;
    wc.sta.pmf_cfg.capable = true;
    using_hint_ = false;
    if (use_hint && hint_ != nullptr && hint_->channel != 0) {
        wc.sta.channel = hint_->channel;
        std::memcpy(wc.sta.bssid, hint_->bssid, sizeof(wc.sta.bssid));
        wc.sta.bssid_set = true;
        using_hint_ = true;
    }
    esp_wifi_set_config(WIFI_IF_STA, &wc);
}

void Net::StartConnect(WifiHint* hint) {
    if (started_) return;
    started_ = true;
    hint_ = hint;
    events_ = xEventGroupCreate();
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        nvs_flash_init();
    }
    LoadCredentials();
    const esp_timer_create_args_t targs = {
        .callback = &OnRetryTimer,
        .arg = this,
        .dispatch_method = ESP_TIMER_TASK,
        .name = "wifi_retry",
        .skip_unhandled_events = true,
    };
    esp_timer_create(&targs, &retry_timer_);
    esp_netif_init();
    esp_event_loop_create_default();
    esp_netif_t* netif = esp_netif_create_default_wifi_sta();
    esp_netif_set_hostname(netif, "note4-fridge-device");
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    esp_wifi_init(&cfg);
    esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, &OnWifiEvent, this, nullptr);
    esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, &OnWifiEvent, this, nullptr);
    esp_wifi_set_storage(WIFI_STORAGE_RAM);
    esp_wifi_set_mode(WIFI_MODE_STA);
    if (creds_.empty()) {
        wifi_failed_ = true;  // 没有任何账号：等配网
        ESP_LOGW(kTag, "no Wi-Fi credentials");
    } else {
        // 上次连上的是哪个网络就先试哪个（快速重连只对它有效）
        bool hinted = false;
        if (hint_ != nullptr && hint_->channel != 0) {
            for (size_t i = 0; i < creds_.size(); ++i) {
                if (creds_[i].ssid == hint_->ssid) {
                    cred_idx_ = i;
                    hinted = true;
                    break;
                }
            }
            if (!hinted) hint_->channel = 0;
        }
        ApplyCred(creds_[cred_idx_], hinted);
    }
    esp_wifi_start();
    // 醒着的时间很短，关掉省电模式：否则每个回包都要等 AP 的下一个 DTIM 信标，HTTP 往返慢几百毫秒
    esp_wifi_set_ps(WIFI_PS_NONE);
    mdns_init();
}

void Net::BeginManual() {
    manual_active_ = false;
    manual_ = true;
    if (retry_timer_ != nullptr) esp_timer_stop(retry_timer_);
    using_hint_ = false;
    esp_wifi_disconnect();
    xEventGroupClearBits(events_, kConnected);
}

void Net::ManualConnect(const std::string& ssid, const std::string& pass) {
    manual_active_ = false;
    esp_wifi_disconnect();
    xEventGroupClearBits(events_, kConnected);
    manual_cred_ = {ssid, pass};
    retries_ = 0;
    last_reason_ = 0;
    wifi_failed_ = false;
    wifi_config_t wc = {};
    std::strncpy(reinterpret_cast<char*>(wc.sta.ssid), ssid.c_str(), sizeof(wc.sta.ssid));
    std::strncpy(reinterpret_cast<char*>(wc.sta.password), pass.c_str(), sizeof(wc.sta.password));
    wc.sta.threshold.authmode = pass.empty() ? WIFI_AUTH_OPEN : WIFI_AUTH_WPA2_PSK;
    wc.sta.pmf_cfg.capable = true;
    // 刚断开时驱动可能还在“连接中”，set_config 会返回 ESP_ERR_WIFI_STATE：稍等再试
    for (int i = 0; i < 20 && esp_wifi_set_config(WIFI_IF_STA, &wc) == ESP_ERR_WIFI_STATE; ++i) {
        vTaskDelay(pdMS_TO_TICKS(50));
    }
    manual_active_ = true;
    if (esp_wifi_connect() != ESP_OK) {
        manual_active_ = false;
        last_reason_ = WIFI_REASON_CONNECTION_FAIL;
        wifi_failed_ = true;
    }
}

void Net::ManualAbort() {
    manual_active_ = false;
    esp_wifi_disconnect();
}

bool Net::WaitConnected(int timeout_ms) {
    if (!started_) StartConnect();
    const TickType_t start = xTaskGetTickCount();
    while (xTaskGetTickCount() - start < pdMS_TO_TICKS(timeout_ms)) {
        if (Connected()) return true;
        if (wifi_failed_) return false;
        vTaskDelay(pdMS_TO_TICKS(50));
    }
    return Connected();
}

bool Net::Connected() const {
    return events_ != nullptr && (xEventGroupGetBits(events_) & kConnected);
}

int Net::rssi() const {
    wifi_ap_record_t ap = {};
    return esp_wifi_sta_get_ap_info(&ap) == ESP_OK ? ap.rssi : 0;
}

const std::string& Net::device_id() {
    if (device_id_.empty()) {
        uint8_t mac[6] = {};
        esp_read_mac(mac, ESP_MAC_WIFI_STA);
        char buf[24];
        std::snprintf(buf, sizeof(buf), "note4-%02x%02x%02x", mac[3], mac[4], mac[5]);
        device_id_ = buf;
    }
    return device_id_;
}

bool Net::UseCachedServer(uint32_t ip) {
    if (ip == 0) return false;
    esp_ip4_addr_t addr = {};
    addr.addr = ip;
    char buf[20];
    std::snprintf(buf, sizeof(buf), IPSTR, IP2STR(&addr));
    server_ = std::string("http://") + buf + ":" + std::to_string(pair::Get().port);
    return true;
}

bool Net::ResolveServer(uint32_t* cached_ip, bool skip_cached) {
    const pair::Config& cfg = pair::Get();
    esp_ip4_addr_t addr = {};
    char ip[20] = {};
    if (!cfg.mdns.empty() && mdns_query_a(cfg.mdns.c_str(), 2000, &addr) == ESP_OK && addr.addr != 0) {
        std::snprintf(ip, sizeof(ip), IPSTR, IP2STR(&addr));
        if (cached_ip) *cached_ip = addr.addr;
        ESP_LOGI(kTag, "mDNS %s.local -> %s", cfg.mdns.c_str(), ip);
    } else if (!skip_cached && cached_ip && *cached_ip != 0) {
        addr.addr = *cached_ip;
        std::snprintf(ip, sizeof(ip), IPSTR, IP2STR(&addr));
        ESP_LOGW(kTag, "mDNS lookup failed, using cached %s", ip);
    } else {
        std::snprintf(ip, sizeof(ip), "%s", cfg.host.c_str());
        // 记下来：下次醒来直接用它，不再先等 mDNS 超时；它也连不上时 Rediscover 会再查 mDNS
        const uint32_t configured = ipaddr_addr(cfg.host.c_str());
        if (cached_ip && configured != IPADDR_NONE) *cached_ip = configured;
        ESP_LOGW(kTag, "mDNS lookup failed, using configured %s", ip);
    }
    server_ = std::string("http://") + ip + ":" + std::to_string(cfg.port);
    return true;
}

void Net::Stop() {
    if (!started_) return;
    stopping_ = true;
    if (retry_timer_ != nullptr) esp_timer_stop(retry_timer_);
    mdns_free();
    esp_wifi_disconnect();
    esp_wifi_stop();
}

// ---------------------------------------------------------------- HTTP

bool Net::Request(const std::string& path, bool post, const uint8_t* data, size_t len,
                  const char* content_type, const char* hk, const char* hv, HttpResult* out, int timeout_ms) {
    out->Reset();
    if (server_.empty() || !Connected()) {
        out->connect_failed = true;
        return false;
    }
    // 路径有的来自后端（固件地址、提醒音频地址）：必须是本机的绝对路径。不以 / 开头、以 @ 开头的路径
    // 拼上去会变成“ip:port 是用户名、@ 后面才是主机”的地址，令牌就发到别人那里了；控制字符和空格会拆开请求行
    if (path.empty() || path[0] != '/' ||
        std::any_of(path.begin(), path.end(), [](char ch) { return static_cast<unsigned char>(ch) <= 0x20; })) {
        ESP_LOGW(kTag, "refusing request path from server");
        return false;
    }
    const std::string url = server_ + path;
    Ctx ctx{out};
    esp_http_client_config_t cfg = {};
    cfg.url = url.c_str();
    cfg.timeout_ms = timeout_ms;
    cfg.event_handler = OnHttpEvent;
    cfg.user_data = &ctx;
    cfg.buffer_size = 4096;
    cfg.buffer_size_tx = 2048;
    cfg.method = post ? HTTP_METHOD_POST : HTTP_METHOD_GET;
    cfg.keep_alive_enable = false;
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (c == nullptr) return false;

    char num[16];
    esp_http_client_set_header(c, "X-Device-Token", pair::Get().token.c_str());
    esp_http_client_set_header(c, "X-Device-Id", device_id().c_str());
    esp_http_client_set_header(c, "X-Fw", ota::Version());  // 编译时间戳，后端据此决定要不要推送新固件
    if (status_.battery >= 0) {
        std::snprintf(num, sizeof(num), "%d", status_.battery);
        esp_http_client_set_header(c, "X-Battery", num);
    }
    esp_http_client_set_header(c, "X-Charging", status_.charging ? "1" : "0");
    wifi_ap_record_t ap = {};
    const bool have_ap = esp_wifi_sta_get_ap_info(&ap) == ESP_OK;
    std::snprintf(num, sizeof(num), "%d", have_ap ? ap.rssi : 0);
    esp_http_client_set_header(c, "X-Rssi", num);
    char ssid_enc[3 * 32 + 1];
    if (have_ap && ap.ssid[0]) {  // 连着哪个 Wi-Fi（百分号编码的 UTF-8）
        size_t o = 0;
        for (const uint8_t* p = ap.ssid; p < ap.ssid + 32 && *p; ++p) {
            if (std::isalnum(*p) || *p == '-' || *p == '_' || *p == '.' || *p == '~') {
                ssid_enc[o++] = static_cast<char>(*p);
            } else {
                std::snprintf(ssid_enc + o, 4, "%%%02X", *p);
                o += 3;
            }
        }
        ssid_enc[o] = 0;
        esp_http_client_set_header(c, "X-Ssid", ssid_enc);
    }
    if (content_type) esp_http_client_set_header(c, "Content-Type", content_type);
    if (hk && hv) esp_http_client_set_header(c, hk, hv);

    bool ok = false;
    esp_err_t err = esp_http_client_open(c, post ? static_cast<int>(len) : 0);
    if (err == ESP_OK) {
        size_t sent = 0;
        while (post && sent < len) {
            const int n = esp_http_client_write(c, reinterpret_cast<const char*>(data + sent),
                                                static_cast<int>(std::min<size_t>(4096, len - sent)));
            if (n <= 0) break;
            sent += static_cast<size_t>(n);
        }
        if (!post || sent == len) {
            const int64_t content_len = esp_http_client_fetch_headers(c);
            out->status = esp_http_client_get_status_code(c);
            size_t cap = content_len > 0 ? static_cast<size_t>(content_len) : 16384;
            out->body = static_cast<uint8_t*>(heap_caps_malloc(cap + 1, MALLOC_CAP_8BIT));
            ok = out->body != nullptr;
            while (ok) {
                if (out->len == cap) {
                    cap *= 2;
                    auto* bigger = static_cast<uint8_t*>(heap_caps_realloc(out->body, cap + 1, MALLOC_CAP_8BIT));
                    if (bigger == nullptr) { ok = false; break; }
                    out->body = bigger;
                }
                const int n = esp_http_client_read(c, reinterpret_cast<char*>(out->body + out->len),
                                                   static_cast<int>(cap - out->len));
                if (n < 0) { ok = false; break; }
                if (n == 0) break;
                out->len += static_cast<size_t>(n);
            }
            if (ok) out->body[out->len] = 0;  // 方便当字符串解析 JSON
            if (ok && content_len > 0 && out->len != static_cast<size_t>(content_len)) ok = false;
        }
    } else {
        out->connect_failed = true;
        ESP_LOGW(kTag, "%s %s: %s", post ? "POST" : "GET", path.c_str(), esp_err_to_name(err));
    }
    esp_http_client_close(c);
    esp_http_client_cleanup(c);
    if (!ok) ESP_LOGW(kTag, "%s %s failed (status %d, %u bytes)", post ? "POST" : "GET", path.c_str(),
                      out->status, static_cast<unsigned>(out->len));
    return ok;
}

bool Net::Get(const std::string& path, HttpResult* out, int timeout_ms) {
    return Request(path, false, nullptr, 0, nullptr, nullptr, nullptr, out, timeout_ms);
}

bool Net::Post(const std::string& path, const uint8_t* data, size_t len, const char* content_type,
               const char* hk, const char* hv, HttpResult* out, int timeout_ms) {
    return Request(path, true, data, len, content_type, hk, hv, out, timeout_ms);
}
