#include "pair.h"

#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <vector>

#include "cJSON.h"
#include "driver/usb_serial_jtag.h"
#include "driver/usb_serial_jtag_vfs.h"
#include "esp_log.h"
#include "esp_system.h"
#include "fridge_config.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "net.h"
#include "nvs.h"
#include "ota.h"

namespace pair {
namespace {

constexpr char kTag[] = "pair";
constexpr char kNs[] = "pair";
constexpr size_t kMaxLine = 1024;
constexpr int kMaxWifi = 4;

Config g_cfg;
bool g_loaded = false;
Net* g_net = nullptr;
bool g_listening = false;
std::atomic<bool> g_restart{false};
std::string g_restart_msg;

std::string NvsStr(nvs_handle_t h, const char* key) {
    size_t n = 0;
    if (nvs_get_str(h, key, nullptr, &n) != ESP_OK || n == 0 || n > 128) return {};
    std::string s(n, '\0');
    if (nvs_get_str(h, key, s.data(), &n) != ESP_OK) return {};
    s.resize(n - 1);  // 去掉结尾的 \0
    return s;
}

void Reply(const std::string& text) {
    const std::string line = "\nNOTE4 " + text + "\n";
    usb_serial_jtag_write_bytes(line.data(), line.size(), pdMS_TO_TICKS(200));
}

std::string Str(const cJSON* obj, const char* key) {
    const cJSON* v = cJSON_GetObjectItemCaseSensitive(obj, key);
    return cJSON_IsString(v) && v->valuestring ? std::string(v->valuestring) : std::string();
}

void Hello() {
    cJSON* o = cJSON_CreateObject();
    cJSON_AddStringToObject(o, "id", g_net ? g_net->device_id().c_str() : "");
    cJSON_AddStringToObject(o, "fw", ota::Version());
    cJSON_AddBoolToObject(o, "paired", Configured());
    cJSON_AddStringToObject(o, "name", g_cfg.name.c_str());
    cJSON_AddStringToObject(o, "host", g_cfg.host.c_str());
    cJSON* wifi = cJSON_AddArrayToObject(o, "wifi");
    for (const auto& s : Net::SavedSsids()) cJSON_AddItemToArray(wifi, cJSON_CreateString(s.c_str()));
    char* txt = cJSON_PrintUnformatted(o);
    Reply(std::string("INFO ") + (txt ? txt : "{}"));
    cJSON_free(txt);
    cJSON_Delete(o);
}

void RequestRestart(const std::string& msg) {
    g_restart_msg = msg;
    g_restart = true;
}

void DoPair(const char* json) {
    cJSON* o = cJSON_Parse(json);
    if (o == nullptr) {
        Reply("ERROR bad_json");
        return;
    }
    const std::string token = Str(o, "token");
    const std::string host = Str(o, "host");
    const std::string mdns = Str(o, "mdns");
    const std::string name = Str(o, "name");
    const cJSON* port_v = cJSON_GetObjectItemCaseSensitive(o, "port");
    const int port = cJSON_IsNumber(port_v) ? port_v->valueint : 8781;
    const cJSON* wifi = cJSON_GetObjectItemCaseSensitive(o, "wifi");

    const char* err = nullptr;
    if (token.empty() || token.size() > 64) err = "bad_token";
    else if (host.empty() && mdns.empty()) err = "no_address";
    else if (host.size() > 63 || mdns.size() > 63 || name.size() > 63) err = "too_long";
    else if (port <= 0 || port > 65535) err = "bad_port";
    std::vector<WifiCred> creds;
    if (err == nullptr && cJSON_IsArray(wifi)) {
        const cJSON* w = nullptr;
        cJSON_ArrayForEach(w, wifi) {
            const std::string ssid = Str(w, "ssid");
            const std::string pass = Str(w, "pass");
            if (ssid.empty() || ssid.size() > 32 || (!pass.empty() && (pass.size() < 8 || pass.size() > 64))) {
                err = "bad_wifi";
                break;
            }
            if (creds.size() < kMaxWifi) creds.push_back({ssid, pass});
        }
    }
    cJSON_Delete(o);
    if (err != nullptr) {
        Reply(std::string("ERROR ") + err);
        return;
    }

    nvs_handle_t h;
    bool ok = nvs_open(kNs, NVS_READWRITE, &h) == ESP_OK;
    if (ok) {
        ok = nvs_set_str(h, "token", token.c_str()) == ESP_OK && nvs_set_str(h, "host", host.c_str()) == ESP_OK &&
             nvs_set_str(h, "mdns", mdns.c_str()) == ESP_OK && nvs_set_str(h, "name", name.c_str()) == ESP_OK &&
             nvs_set_i32(h, "port", port) == ESP_OK && nvs_commit(h) == ESP_OK;
        nvs_close(h);
    }
    // 倒着存：SaveCredentials 把新的放最前面，这样列表里第一个仍是第一个
    for (auto it = creds.rbegin(); ok && it != creds.rend(); ++it) ok = Net::SaveCredentials(it->ssid, it->pass);
    if (!ok) {
        Reply("ERROR nvs");
        return;
    }
    ESP_LOGW(kTag, "paired with %s (%s / %s:%d), %u Wi-Fi", name.c_str(), mdns.c_str(), host.c_str(), port,
             static_cast<unsigned>(creds.size()));
    Reply("PAIRED");
    RequestRestart(name.empty() ? std::string("Paired") : "Paired with " + name);
}

void DoUnpair() {
    nvs_handle_t h;
    if (nvs_open(kNs, NVS_READWRITE, &h) == ESP_OK) {
        nvs_erase_all(h);
        nvs_commit(h);
        nvs_close(h);
    }
    ESP_LOGW(kTag, "unpaired");
    Reply("UNPAIRED");
    RequestRestart("Unpaired");
}

void Handle(const char* line) {
    // 只认 "NOTE4 " 开头的行；前面可能粘着终端发来的别的字符，找一下
    const char* p = std::strstr(line, "NOTE4 ");
    if (p == nullptr) return;
    p += 6;
    if (g_restart) {
        Reply("ERROR restarting");
    } else if (std::strncmp(p, "HELLO", 5) == 0) {
        Hello();
    } else if (std::strncmp(p, "PAIR ", 5) == 0) {
        DoPair(p + 5);
    } else if (std::strncmp(p, "UNPAIR", 6) == 0) {
        DoUnpair();
    } else {
        Reply("ERROR unknown_command");
    }
}

void ListenerTask(void*) {
    static char line[kMaxLine];
    size_t n = 0;
    bool overflow = false;
    uint8_t buf[64];
    int64_t restart_at = 0;
    while (true) {
        const int r = usb_serial_jtag_read_bytes(buf, sizeof(buf), pdMS_TO_TICKS(200));
        for (int i = 0; i < r; ++i) {
            const char c = static_cast<char>(buf[i]);
            if (c == '\r') continue;
            if (c == '\n') {
                line[n] = 0;
                if (!overflow && n > 0) Handle(line);
                n = 0;
                overflow = false;
            } else if (n < kMaxLine - 1) {
                line[n++] = c;
            } else {
                overflow = true;  // 太长的行整行丢掉
            }
        }
        // 主循环应该已经提示并重启了；它卡在别处时这里兜底
        if (g_restart) {
            const int64_t now = esp_log_timestamp();
            if (restart_at == 0) restart_at = now + 8000;
            if (now > restart_at) esp_restart();
        }
    }
}

}  // namespace

void Load() {
    g_cfg = Config();
    g_cfg.port = FRIDGE_SERVER_PORT;
    nvs_handle_t h;
    if (nvs_open(kNs, NVS_READONLY, &h) == ESP_OK) {
        g_cfg.token = NvsStr(h, "token");
        if (!g_cfg.token.empty()) {
            g_cfg.from_nvs = true;
            g_cfg.host = NvsStr(h, "host");
            g_cfg.mdns = NvsStr(h, "mdns");
            g_cfg.name = NvsStr(h, "name");
            int32_t port = 0;
            if (nvs_get_i32(h, "port", &port) == ESP_OK && port > 0 && port < 65536) g_cfg.port = port;
        }
        nvs_close(h);
    }
    if (!g_cfg.from_nvs) {
        g_cfg.token = FRIDGE_DEVICE_TOKEN;
        g_cfg.host = FRIDGE_SERVER_IP;
        g_cfg.mdns = FRIDGE_SERVER_MDNS;
    }
    g_loaded = true;
    ESP_LOGI(kTag, "%s: mdns=\"%s\" host=\"%s\" port=%d", g_cfg.from_nvs ? "paired" : "built-in",
             g_cfg.mdns.c_str(), g_cfg.host.c_str(), g_cfg.port);
}

const Config& Get() {
    if (!g_loaded) Load();
    return g_cfg;
}

bool Configured() {
    const Config& c = Get();
    return !c.token.empty() && (!c.host.empty() || !c.mdns.empty());
}

void StartUsbListener(Net* net) {
    g_net = net;
    if (g_listening) return;
    usb_serial_jtag_driver_config_t cfg = {};
    cfg.rx_buffer_size = 1024;
    cfg.tx_buffer_size = 1024;
    if (!usb_serial_jtag_is_driver_installed()) {
        const esp_err_t err = usb_serial_jtag_driver_install(&cfg);
        if (err != ESP_OK) {
            ESP_LOGE(kTag, "usb serial driver: %s", esp_err_to_name(err));
            return;
        }
    }
    usb_serial_jtag_vfs_use_driver();  // 日志也走驱动（没插电脑时写不出去会丢，不会卡住）
    g_listening = xTaskCreate(ListenerTask, "pair_usb", 4096, nullptr, 3, nullptr) == pdPASS;
    ESP_LOGI(kTag, "listening for pairing on USB");
}

bool RestartRequested() { return g_restart; }

const std::string& RestartMessage() { return g_restart_msg; }

}  // namespace pair
