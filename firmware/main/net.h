#pragma once

#include <cstddef>
#include <cstdint>
#include <map>
#include <string>
#include <vector>

#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"

struct HttpResult {
    int status = 0;
    uint8_t* body = nullptr;  // heap_caps_malloc（大块在 PSRAM），由 HttpResult 释放
    size_t len = 0;
    std::map<std::string, std::string> headers;  // 键为小写
    bool connect_failed = false;  // 根本没连上（请求没发出去）：后端肯定没收到，可以放心改走离线

    HttpResult() = default;
    HttpResult(const HttpResult&) = delete;
    HttpResult& operator=(const HttpResult&) = delete;
    ~HttpResult();
    void Reset();
    std::string Header(const char* key) const;
    int HeaderInt(const char* key, int fallback) const;
    int64_t HeaderInt64(const char* key, int64_t fallback) const;
    // 接管 body 的所有权
    uint8_t* Release();
};

struct DeviceStatus {
    int battery = -1;
    bool charging = false;
};

// 上次连上的 AP（深睡时放在 RTC 内存里）。有它就从那个信道、那个 BSSID 直接连，不用把信道挨个扫一遍；
// 连不上（换了路由器 / 信道）就清掉，回到普通扫描。只对 ssid 这个网络有效（配网后可能换了网络）。
struct WifiHint {
    uint8_t bssid[6];
    uint8_t channel;  // 0 = 没有
    char ssid[33];
};

struct WifiCred {
    std::string ssid;
    std::string pass;
};

// Wi-Fi 账号按顺序试：存在 NVS 里的（命名空间 "wifi"，最多 kMaxSaved 个，最近配的在前；手机配网和 USB 配对都往这里存）
// → 编译进来的主 Wi-Fi → 备用 Wi-Fi（同一个密码，FRIDGE_WIFI_EXTRA_SSIDS）。一个连不上（密码错 / 找不到 / 超时）或者连着连着断了，就换下一个，转圈试；
// 一圈都不行就报 wifi_failed()，过一会儿再从头来一圈（一直重试，不放弃）。
// 连上的那个记进 WifiHint，下次醒来先试它。
class Net {
public:
    void StartConnect(WifiHint* hint = nullptr);
    bool WaitConnected(int timeout_ms);
    bool Connected() const;
    bool wifi_failed() const { return wifi_failed_; }
    bool HasCredentials() const { return !creds_.empty(); }
    size_t cred_count() const { return creds_.size(); }
    // 现在用的（或第一个要试的）网络名；没有账号时为空
    std::string ssid() const;
    // 存进 NVS 放到最前面（同名的替换掉），下次开机优先用；最多留 kMaxSaved 个
    static bool SaveCredentials(const std::string& ssid, const std::string& pass);
    static std::vector<std::string> SavedSsids();
    static constexpr int kMaxSaved = 4;

    // 配网模式（provision.cc）：停掉自动重连和换网络，只按给的账号连；
    // 结果看 Connected() / wifi_failed() / last_reason()
    void BeginManual();
    void ManualConnect(const std::string& ssid, const std::string& pass);
    void ManualAbort();
    int last_reason() const { return last_reason_; }
    // 直接用上次找到的服务器地址（不查 mDNS）；ip 为 0 时返回 false
    bool UseCachedServer(uint32_t ip);
    // 用 mDNS 找服务器（最多等 2 秒），找不到用上次的地址，再不行用配置里的 IP。
    // cached_ip 是上次的地址（深睡后保留在 RTC 内存里），这里会更新它；skip_cached：上次的地址已知连不上
    bool ResolveServer(uint32_t* cached_ip, bool skip_cached = false);
    const std::string& server() const { return server_; }

    void SetStatus(const DeviceStatus& s) { status_ = s; }
    bool Get(const std::string& path, HttpResult* out, int timeout_ms = 15000);
    bool Post(const std::string& path, const uint8_t* data, size_t len, const char* content_type,
              const char* extra_header_key, const char* extra_header_value, HttpResult* out,
              int timeout_ms = 60000);
    void Stop();
    const std::string& device_id();
    int rssi() const;

private:
    void LoadCredentials();
    void ApplyCred(const WifiCred& c, bool use_hint);
    bool Request(const std::string& path, bool post, const uint8_t* data, size_t len,
                 const char* content_type, const char* hk, const char* hv, HttpResult* out, int timeout_ms);
    static void OnWifiEvent(void* arg, const char* base, int32_t id, void* data);
    static void OnRetryTimer(void* arg);
    void NextCred(int reason);

    EventGroupHandle_t events_ = nullptr;
    bool started_ = false;
    volatile bool wifi_failed_ = false;
    int retries_ = 0;
    WifiHint* hint_ = nullptr;
    bool using_hint_ = false;
    volatile bool stopping_ = false;  // 睡前自己断开的，不要重连、不要清掉 hint
    std::vector<WifiCred> creds_;
    size_t cred_idx_ = 0;
    size_t failed_in_cycle_ = 0;  // 这一圈里已经放弃了几个网络
    esp_timer_handle_t retry_timer_ = nullptr;
    volatile bool manual_ = false;         // 配网模式
    volatile bool manual_active_ = false;  // 配网模式下正在连
    WifiCred manual_cred_;
    volatile int last_reason_ = 0;         // 最近一次断开的原因（wifi_err_reason_t）
    std::string server_;
    std::string device_id_;
    DeviceStatus status_;
};
