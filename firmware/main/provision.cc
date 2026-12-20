#include "provision.h"

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <vector>

#include "cJSON.h"
#include "esp_http_server.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "fridge_config.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_random.h"
#include "net.h"
#include "pair.h"
#include "ota.h"

namespace provision {
namespace {

constexpr char kTag[] = "provision";
constexpr size_t kMaxNetworks = 20;
constexpr int64_t kConnectTimeoutMs = 25000;  // 驱动自己报不出结果时（一直在试）最多等这么久
constexpr int kMaxBody = 512;

struct Network {
    std::string ssid;
    int rssi;
    bool secure;
    int channel;
};

std::mutex g_mu;  // 网页服务任务和主任务共用下面这些
Net* g_net = nullptr;
httpd_handle_t g_server = nullptr;
std::string g_device_id;
std::string g_saved_ssid;  // 进配网时设备记着的网络（/api/info）
State g_state = State::kIdle;
std::string g_ssid;
std::string g_ip;
std::string g_reason;
bool g_pending = false;
WifiCred g_req;      // 手机刚提交、还没开始试的
WifiCred g_trying;   // 正在试的（连上就存它）
int64_t g_started_ms = 0;
int64_t g_submit_ms = 0;
std::vector<Network> g_networks;

int64_t NowMs() { return esp_timer_get_time() / 1000; }

const char* StateName(State s) {
    switch (s) {
        case State::kConnecting: return "connecting";
        case State::kConnected: return "connected";
        case State::kFailed: return "failed";
        default: return "idle";
    }
}

const char* ReasonFor(int reason) {
    switch (reason) {
        case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:
        case WIFI_REASON_AUTH_FAIL:
        case WIFI_REASON_HANDSHAKE_TIMEOUT:
        case WIFI_REASON_MIC_FAILURE:
            return "wrong_password";
        case WIFI_REASON_NO_AP_FOUND:
        case WIFI_REASON_NO_AP_FOUND_W_COMPATIBLE_SECURITY:
        case WIFI_REASON_NO_AP_FOUND_IN_AUTHMODE_THRESHOLD:
        case WIFI_REASON_NO_AP_FOUND_IN_RSSI_THRESHOLD:
            return "not_found";
        case WIFI_REASON_BEACON_TIMEOUT:
        case WIFI_REASON_ASSOC_EXPIRE:
        case WIFI_REASON_AUTH_EXPIRE:
            return "timeout";
        default:
            return "other";
    }
}

bool ValidUtf8(const uint8_t* s) {
    while (*s) {
        int n = 0;
        if (*s < 0x80) n = 0;
        else if ((*s & 0xE0) == 0xC0) n = 1;
        else if ((*s & 0xF0) == 0xE0) n = 2;
        else if ((*s & 0xF8) == 0xF0) n = 3;
        else return false;
        ++s;
        for (int i = 0; i < n; ++i, ++s) {
            if ((*s & 0xC0) != 0x80) return false;
        }
    }
    return true;
}

// 阻塞扫描（2–3 秒）。正在连接时驱动不让扫，返回 false，保留上次的结果
bool Scan() {
    wifi_scan_config_t cfg = {};
    if (esp_wifi_scan_start(&cfg, true) != ESP_OK) {
        ESP_LOGW(kTag, "scan not possible right now");
        return false;
    }
    uint16_t n = 0;
    esp_wifi_scan_get_ap_num(&n);
    n = std::min<uint16_t>(n, 40);
    std::vector<wifi_ap_record_t> recs(n);
    if (n == 0 || esp_wifi_scan_get_ap_records(&n, recs.data()) != ESP_OK) {
        esp_wifi_clear_ap_list();
        n = 0;
    }
    recs.resize(n);
    std::sort(recs.begin(), recs.end(), [](const wifi_ap_record_t& a, const wifi_ap_record_t& b) { return a.rssi > b.rssi; });
    std::vector<Network> out;
    for (const auto& r : recs) {
        if (r.ssid[0] == 0 || !ValidUtf8(r.ssid)) continue;
        const std::string ssid(reinterpret_cast<const char*>(r.ssid));
        if (std::any_of(out.begin(), out.end(), [&](const Network& x) { return x.ssid == ssid; })) continue;
        out.push_back({ssid, r.rssi, r.authmode != WIFI_AUTH_OPEN, r.primary});
        if (out.size() >= kMaxNetworks) break;
    }
    ESP_LOGI(kTag, "scan: %u networks", static_cast<unsigned>(out.size()));
    std::lock_guard<std::mutex> lk(g_mu);
    g_networks = std::move(out);
    return true;
}

esp_err_t SendJson(httpd_req_t* req, cJSON* root, const char* status = "200 OK") {
    char* text = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    httpd_resp_set_status(req, status);
    httpd_resp_set_type(req, "application/json; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    const esp_err_t err = httpd_resp_send(req, text ? text : "{}", HTTPD_RESP_USE_STRLEN);
    cJSON_free(text);
    return err;
}

esp_err_t SendError(httpd_req_t* req, const char* msg) {
    cJSON* root = cJSON_CreateObject();
    cJSON_AddBoolToObject(root, "ok", false);
    cJSON_AddStringToObject(root, "error", msg);
    return SendJson(req, root, "400 Bad Request");
}

esp_err_t OnInfo(httpd_req_t* req) {
    cJSON* root = cJSON_CreateObject();
    std::lock_guard<std::mutex> lk(g_mu);
    cJSON_AddStringToObject(root, "device_id", g_device_id.c_str());
    cJSON_AddStringToObject(root, "fw", ota::Version());
    cJSON_AddStringToObject(root, "ssid", g_saved_ssid.c_str());
    cJSON_AddStringToObject(root, "state", StateName(g_state));
    return SendJson(req, root);
}

esp_err_t OnScan(httpd_req_t* req) {
    bool refresh = false;
    char q[32];
    if (httpd_req_get_url_query_str(req, q, sizeof(q)) == ESP_OK) {
        char v[4] = {};
        refresh = httpd_query_key_value(q, "refresh", v, sizeof(v)) == ESP_OK && v[0] == '1';
    }
    bool empty;
    {
        std::lock_guard<std::mutex> lk(g_mu);
        empty = g_networks.empty();
    }
    if (refresh || empty) Scan();
    cJSON* root = cJSON_CreateObject();
    cJSON* list = cJSON_AddArrayToObject(root, "networks");
    std::lock_guard<std::mutex> lk(g_mu);
    for (const auto& n : g_networks) {
        cJSON* o = cJSON_CreateObject();
        cJSON_AddStringToObject(o, "ssid", n.ssid.c_str());
        cJSON_AddNumberToObject(o, "rssi", n.rssi);
        cJSON_AddBoolToObject(o, "secure", n.secure);
        cJSON_AddNumberToObject(o, "channel", n.channel);
        cJSON_AddItemToArray(list, o);
    }
    return SendJson(req, root);
}

esp_err_t OnWifi(httpd_req_t* req) {
    const int total = static_cast<int>(req->content_len);
    if (total <= 0 || total > kMaxBody) return SendError(req, "body must be JSON up to 512 bytes");
    char body[kMaxBody + 1];
    int got = 0;
    while (got < total) {
        const int n = httpd_req_recv(req, body + got, total - got);
        if (n == HTTPD_SOCK_ERR_TIMEOUT) continue;
        if (n <= 0) return ESP_FAIL;
        got += n;
    }
    body[got] = 0;
    cJSON* root = cJSON_Parse(body);
    if (root == nullptr) return SendError(req, "invalid JSON");
    const cJSON* ssid = cJSON_GetObjectItem(root, "ssid");
    const cJSON* pass = cJSON_GetObjectItem(root, "password");
    const std::string s = cJSON_IsString(ssid) ? ssid->valuestring : "";
    const std::string p = cJSON_IsString(pass) ? pass->valuestring : "";
    cJSON_Delete(root);
    if (s.empty() || s.size() > 32) return SendError(req, "ssid must be 1-32 bytes");
    if (!p.empty() && (p.size() < 8 || p.size() > 63)) return SendError(req, "password must be empty or 8-63 characters");
    {
        std::lock_guard<std::mutex> lk(g_mu);
        g_req = {s, p};
        g_pending = true;
        g_state = State::kConnecting;
        g_ssid = s;
        g_ip.clear();
        g_reason.clear();
        g_submit_ms = NowMs();
    }
    ESP_LOGI(kTag, "phone sent credentials for \"%s\"", s.c_str());
    cJSON* out = cJSON_CreateObject();
    cJSON_AddBoolToObject(out, "ok", true);
    cJSON_AddStringToObject(out, "state", "connecting");
    return SendJson(req, out, "202 Accepted");
}

esp_err_t OnStatus(httpd_req_t* req) {
    cJSON* root = cJSON_CreateObject();
    std::lock_guard<std::mutex> lk(g_mu);
    cJSON_AddStringToObject(root, "state", StateName(g_state));
    cJSON_AddStringToObject(root, "ssid", g_ssid.c_str());
    cJSON_AddStringToObject(root, "ip", g_ip.c_str());
    cJSON_AddStringToObject(root, "reason", g_reason.c_str());
    return SendJson(req, root);
}

// 给没有小程序的人用：手机连上热点后浏览器打开 http://192.168.4.1
constexpr char kPage[] = R"HTML(<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>墨水屏 Wi-Fi 设置</title>
<style>body{font:16px -apple-system,"PingFang SC",sans-serif;margin:0 auto;padding:16px;max-width:480px;color:#222}
h1{font-size:20px}label{display:block;margin-top:12px;color:#555;font-size:14px}
input,select,button{font-size:16px;width:100%;box-sizing:border-box;padding:10px;margin-top:4px;border:1px solid #bbb;border-radius:6px;background:#fff}
button{background:#222;color:#fff;border:0;margin-top:16px}button.l{background:#eee;color:#222}#msg{margin-top:16px;font-weight:600}</style></head>
<body><h1>墨水屏 Wi-Fi 设置</h1><div id="cur"></div>
<label>选择网络（只支持 2.4 GHz）</label><select id="list"><option value="">正在扫描…</option></select>
<button class="l" id="rescan" type="button">重新扫描</button>
<label>或手动输入网络名</label><input id="ssid" maxlength="32" autocomplete="off">
<label>密码（没有密码就留空）</label><input id="pw" type="password" autocomplete="off">
<button id="go" type="button">连接</button><div id="msg"></div>
<script>
const $=i=>document.getElementById(i),msg=t=>$('msg').textContent=t;
const R={wrong_password:'密码不对',not_found:'找不到这个网络（只支持 2.4 GHz）',timeout:'连接超时',other:'连接失败'};
async function j(u,o){const r=await fetch(u,o);return r.json()}
async function scan(f){const l=$('list');l.innerHTML='<option value="">正在扫描…</option>';
try{const d=await j('/api/scan'+(f?'?refresh=1':''));l.innerHTML='';const z=document.createElement('option');z.value='';z.textContent='（选择网络）';l.appendChild(z);
d.networks.forEach(n=>{const o=document.createElement('option');o.value=n.ssid;o.textContent=n.ssid+'  '+n.rssi+' dBm'+(n.secure?'':'  开放');l.appendChild(o)})}
catch(e){l.innerHTML='<option value="">扫描失败，点重新扫描</option>'}}
j('/api/info').then(d=>{$('cur').textContent='设备 '+d.device_id+'，现在记着的网络：'+(d.ssid||'无')}).catch(()=>{});
$('rescan').onclick=()=>scan(true);
$('go').onclick=async()=>{const s=$('ssid').value.trim()||$('list').value,p=$('pw').value;
if(!s)return msg('请选择或输入网络名');if(new TextEncoder().encode(s).length>32)return msg('网络名太长');
if(p&&(p.length<8||p.length>63))return msg('密码要 8–63 位，没有密码就留空');
msg('正在提交…');try{const d=await j('/api/wifi',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ssid:s,password:p})});
if(!d.ok)return msg('提交失败：'+d.error)}catch(e){return msg('提交失败，请确认手机还连着设备的热点')}
let miss=0;const t=setInterval(async()=>{try{const d=await j('/api/status');miss=0;
if(d.state==='connecting')msg('正在连接 '+d.ssid+' …');
else if(d.state==='connected'){clearInterval(t);msg('已连上 '+d.ssid+'（'+d.ip+'），设备马上重启，热点会关掉。')}
else if(d.state==='failed'){clearInterval(t);msg((R[d.reason]||'连接失败')+'，请检查后重试。')}}
catch(e){if(++miss>=4){clearInterval(t);msg('和设备的连接断了：多半已经连上新网络（热点换了信道），请看设备屏幕上的结果。')}}},1000)};
scan(false);
</script></body></html>
)HTML";

esp_err_t OnRoot(httpd_req_t* req) {
    httpd_resp_set_type(req, "text/html; charset=utf-8");
    httpd_resp_set_hdr(req, "Cache-Control", "no-store");
    return httpd_resp_send(req, kPage, HTTPD_RESP_USE_STRLEN);
}

}  // namespace

std::string ApSsid() {
    uint8_t mac[6] = {};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    char buf[16];
    std::snprintf(buf, sizeof(buf), "NOTE4-%02X%02X%02X", mac[3], mac[4], mac[5]);
    return buf;
}

// 热点密码：每次开机随机生成（屏幕上显示），不再由令牌推出来——没配对的设备令牌是空的，
// 以前所有没配对的设备密码都一样，看了公开代码就能算出来。去掉了容易看错的 0/o、1/l/i
std::string ApPassword() {
    static std::string pass;
    if (pass.empty()) {
        constexpr char kAlphabet[] = "abcdefghjkmnpqrstuvwxyz23456789";
        constexpr size_t kN = sizeof(kAlphabet) - 1;
        while (pass.size() < 10) {
            const uint32_t r = esp_random();  // Wi-Fi 开着时是真随机数
            if (r >= UINT32_MAX - UINT32_MAX % kN) continue;  // 去掉取余的偏差
            pass += kAlphabet[r % kN];
        }
    }
    return pass;
}

bool Start(Net* net) {
    g_net = net;
    g_device_id = net->device_id();
    g_saved_ssid = net->ssid();
    net->BeginManual();  // 停掉自动重连，扫描和试连都由这里管
    vTaskDelay(pdMS_TO_TICKS(300));
    Scan();  // 先扫一次：手机打开页面时马上有列表

    static esp_netif_t* ap_netif = nullptr;
    if (ap_netif == nullptr) ap_netif = esp_netif_create_default_wifi_ap();
    const std::string ssid = ApSsid();
    const std::string pass = ApPassword();
    wifi_config_t ap = {};
    std::memcpy(ap.ap.ssid, ssid.data(), ssid.size());
    ap.ap.ssid_len = static_cast<uint8_t>(ssid.size());
    std::memcpy(ap.ap.password, pass.data(), pass.size());
    ap.ap.channel = 1;
    ap.ap.authmode = WIFI_AUTH_WPA2_PSK;
    ap.ap.max_connection = 2;
    ap.ap.pmf_cfg.required = false;
    // 先停再开，免得热点先用默认配置（开放的 ESP_xxxx）出来一下
    esp_wifi_stop();
    esp_wifi_set_mode(WIFI_MODE_APSTA);
    esp_err_t err = esp_wifi_set_config(WIFI_IF_AP, &ap);
    if (err == ESP_OK) err = esp_wifi_start();
    if (err != ESP_OK) {
        ESP_LOGE(kTag, "hotspot failed: %s", esp_err_to_name(err));
        return false;
    }
    esp_wifi_set_ps(WIFI_PS_NONE);

    httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
    cfg.stack_size = 6144;
    cfg.max_open_sockets = 4;
    cfg.lru_purge_enable = true;
    if (httpd_start(&g_server, &cfg) != ESP_OK) {
        ESP_LOGE(kTag, "http server failed");
        return false;
    }
    const httpd_uri_t uris[] = {
        {.uri = "/", .method = HTTP_GET, .handler = OnRoot, .user_ctx = nullptr},
        {.uri = "/api/info", .method = HTTP_GET, .handler = OnInfo, .user_ctx = nullptr},
        {.uri = "/api/scan", .method = HTTP_GET, .handler = OnScan, .user_ctx = nullptr},
        {.uri = "/api/wifi", .method = HTTP_POST, .handler = OnWifi, .user_ctx = nullptr},
        {.uri = "/api/status", .method = HTTP_GET, .handler = OnStatus, .user_ctx = nullptr},
    };
    for (const auto& u : uris) httpd_register_uri_handler(g_server, &u);
    ESP_LOGI(kTag, "hotspot %s up, http://192.168.4.1", ssid.c_str());
    return true;
}

State Poll() {
    std::unique_lock<std::mutex> lk(g_mu);
    if (g_pending) {
        g_pending = false;
        const WifiCred req = g_req;
        lk.unlock();
        ESP_LOGI(kTag, "trying \"%s\"", req.ssid.c_str());
        g_net->ManualConnect(req.ssid, req.pass);  // 不阻塞（最多等驱动一秒）
        lk.lock();
        g_trying = req;
        g_started_ms = NowMs();
        return g_state;
    }
    if (g_state != State::kConnecting) return g_state;
    if (g_net->Connected()) {
        esp_netif_ip_info_t info = {};
        esp_netif_t* sta = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
        char ip[16] = {};
        if (sta != nullptr && esp_netif_get_ip_info(sta, &info) == ESP_OK) {
            std::snprintf(ip, sizeof(ip), IPSTR, IP2STR(&info.ip));
        }
        g_ip = ip;
        if (Net::SaveCredentials(g_trying.ssid, g_trying.pass)) {
            ESP_LOGI(kTag, "connected to \"%s\" (%s), saved", g_trying.ssid.c_str(), ip);
        } else {
            ESP_LOGE(kTag, "connected to \"%s\" but saving to NVS failed", g_trying.ssid.c_str());
        }
        g_state = State::kConnected;
    } else if (g_net->wifi_failed()) {
        g_reason = ReasonFor(g_net->last_reason());
        g_state = State::kFailed;
        ESP_LOGW(kTag, "\"%s\" failed: %s (%d)", g_trying.ssid.c_str(), g_reason.c_str(), g_net->last_reason());
    } else if (NowMs() - g_started_ms > kConnectTimeoutMs) {
        g_net->ManualAbort();
        g_reason = "timeout";
        g_state = State::kFailed;
        ESP_LOGW(kTag, "\"%s\" timed out", g_trying.ssid.c_str());
    }
    return g_state;
}

std::string Ssid() {
    std::lock_guard<std::mutex> lk(g_mu);
    return g_ssid;
}

std::string Reason() {
    std::lock_guard<std::mutex> lk(g_mu);
    return g_reason;
}

int64_t LastSubmitMs() {
    std::lock_guard<std::mutex> lk(g_mu);
    return g_submit_ms;
}

}  // namespace provision
