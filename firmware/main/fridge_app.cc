#include "fridge_app.h"

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <initializer_list>
#include <new>

#include "blobstore.h"
#include "cJSON.h"
#include "cjk.h"
#include "cloud.h"
#include "driver/gpio.h"
#include "esp_attr.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "fridge_config.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "offline.h"
#include "pair.h"
#include "provision.h"
#include "store.h"
#include "zectrix_board_config.h"
#include "zectrix_canvas.h"
#include "zectrix_nfc.h"

namespace {

constexpr char kTag[] = "fridge";
constexpr uint32_t kRtcMagic = 0x46524434;  // "FRD4"（RtcState 结构变了就改它）
constexpr char kNvsNs[] = "fridge";
constexpr int kMaxAlarms = 12;
constexpr int kMaxAcks = 4;
constexpr int kRingSeconds = 60;
constexpr int kSpeechEveryMs = 20000;  // 响铃的 60 秒里每 20 秒再说一遍（以前只说一句，容易错过）
constexpr int kFullRefreshTicks = 60;  // 时钟局刷这么多次后，下次同步时全刷一次清残影
constexpr size_t kClockRectMax = 4096; // 时钟区域位图上限（232×88 约 2.5 KB）
constexpr int kConfigTimeoutMs = 5000;
// 无线更新后的新固件开机这么久还没连上后端：退回旧版本。在这之前不深睡（路由器分配地址偶尔要一两分钟）
constexpr int64_t kOtaVerifyMs = 5 * 60 * 1000;
constexpr int64_t kSetupTimeoutMs = 10 * 60 * 1000;  // 配网模式这么久没配好（从进入或最近一次提交算）就退出
constexpr int64_t kAnimWindowMs = 10 * 60 * 1000;
// 电脑不在线（离线模式）
constexpr int kOfflineProbeMs = 1500;          // 已知后端连不上时，试探一次等多久（醒着时每 30 秒试一次，别让按键等太久）
constexpr int64_t kOfflineRetryMs = 30000;
constexpr int64_t kMdnsRecheckS = 300;         // 连不上时最多多久重新查一次 mDNS（电脑可能换了 IP）
constexpr int64_t kFrameCacheEveryS = 3600;    // 有时钟 / 一直在变的页面，缓存最多一小时重写一次（省 flash 寿命）
constexpr int64_t kFrameCacheMinS = 600;       // 其他页面内容变了也最多十分钟重写一次
constexpr int kFooterY = 270;                  // 后端页面的页脚分隔线（render.FOOTER_Y）  // 状态变了或有人按键后动画动多久（墨水屏局刷有寿命，不一直动）  // 醒来后第一个请求：地址失效时别等太久，好尽快改查 mDNS

struct AlarmSlot {
    char id[40];
    int64_t at;
    uint8_t done;
    uint8_t is_timer;
    uint8_t rings;  // 没人按键、已经再响过几次（下一次在 at + rings × repeat_s）
    char title[48]; // 提醒内容（UTF-8）：电脑不在线时设备自己画提醒页、自己合成朗读
};

struct PendingAck {
    char id[40];
    char action[10];
};

// 深睡时保留在 RTC 内存里的状态
struct RtcState {
    uint32_t magic;
    char frame_hash[24];      // 屏上服务器画面的 hash
    int screen;               // 当前第几屏
    int screens;              // 一共几屏
    uint8_t clock_on_screen;  // 当前画面有本地走时的时钟
    char clock_text[8];       // 屏上时钟现在显示的文字
    int ticks_since_full;
    int sleep_s;
    int poll_s;
    int clock_minutes;
    uint8_t clock_24h;
    char tz[64];
    char glyph_hash[24];
    uint32_t server_ip;
    WifiHint wifi;            // 上次连上的 AP，下次直接连
    int64_t last_sync;
    int alarm_count;
    AlarmSlot alarms[kMaxAlarms];
    int ack_count;
    PendingAck acks[kMaxAcks];
    int32_t repeat_s;         // 待办提醒没人确认：每隔这么久再响（0 = 只响一次），/config 的 alarm_repeat_s
    int32_t repeat_window_s;  // 最多再响到过点这么久，/config 的 alarm_repeat_window_s
    int64_t offline_since;    // 后端连不上的时刻（0 = 上次连上了）
    int64_t last_mdns;        // 上次查 mDNS 的时刻
};
RTC_DATA_ATTR RtcState g_rtc;

// 这个提醒下一次该响的时刻（没人确认的待办每隔 repeat_s 再响）
int64_t DueAt(const AlarmSlot& s) { return s.at + static_cast<int64_t>(s.rings) * g_rtc.repeat_s; }

int64_t NowMs() { return esp_timer_get_time() / 1000; }

void RtcInit() {
    if (g_rtc.magic != kRtcMagic) {
        std::memset(&g_rtc, 0, sizeof(g_rtc));
        g_rtc.magic = kRtcMagic;
        g_rtc.screens = 1;
        g_rtc.sleep_s = 900;
        g_rtc.poll_s = 300;
        g_rtc.clock_minutes = 1;
        g_rtc.clock_24h = 1;
        g_rtc.repeat_s = 300;
        g_rtc.repeat_window_s = 600;  // 默认最多响 3 次（过点、+5、+10 分钟）；连上后端后按 /config
    }
}

void NvsInit() {
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        nvs_flash_erase();
        nvs_flash_init();
    }
}

int LocalDay(int64_t t) {
    const time_t tt = static_cast<time_t>(t);
    tm lt = {};
    localtime_r(&tt, &lt);
    return lt.tm_year * 400 + lt.tm_yday;
}

const char* JStr(const cJSON* obj, const char* key) {
    const cJSON* v = cJSON_GetObjectItem(obj, key);
    return cJSON_IsString(v) ? v->valuestring : nullptr;
}

int JInt(const cJSON* obj, const char* key, int fallback) {
    const cJSON* v = cJSON_GetObjectItem(obj, key);
    return cJSON_IsNumber(v) ? v->valueint : fallback;
}

// 本地日期 + 时间 → epoch；没给日期时：今天这个点还没过就是今天，过了就是明天（和后端 todos.add 一样）
int64_t LocalEpoch(const char* date, const char* hm, int64_t now) {
    int h = 0, mi = 0;
    if (hm == nullptr || std::sscanf(hm, "%d:%d", &h, &mi) != 2) return 0;
    const time_t tn = static_cast<time_t>(now);
    tm t = {};
    localtime_r(&tn, &t);
    int y = 0, mo = 0, d = 0;
    if (date != nullptr && std::sscanf(date, "%d-%d-%d", &y, &mo, &d) == 3) {
        t.tm_year = y - 1900;
        t.tm_mon = mo - 1;
        t.tm_mday = d;
    }
    t.tm_hour = h;
    t.tm_min = mi;
    t.tm_sec = 0;
    t.tm_isdst = -1;
    int64_t at = mktime(&t);
    if (date == nullptr && at <= now) at += 86400;
    return at;
}

std::string Duration(int seconds) {
    const int h = seconds / 3600, m = seconds % 3600 / 60, s = seconds % 60;
    std::string out;
    if (h) out += std::to_string(h) + "小时";
    if (m) out += std::to_string(m) + "分钟";
    if (s && !h) out += std::to_string(s) + "秒";
    return out.empty() ? "0秒" : out;
}

// 画英文提示用的整屏画布（15000 字节）。不能放在栈上：主任务栈只有 10 KB，以前放栈上一画就栈溢出重启。
// 放在 PSRAM 里，大家共用（都在主任务里画，用前各自 Clear）
ZectrixCanvas& SharedCanvas() {
    static ZectrixCanvas* canvas = nullptr;
    if (canvas == nullptr) {
        void* mem = heap_caps_malloc(sizeof(ZectrixCanvas), MALLOC_CAP_SPIRAM);
        if (mem == nullptr) mem = heap_caps_malloc(sizeof(ZectrixCanvas), MALLOC_CAP_8BIT);
        canvas = new (mem) ZectrixCanvas();
    }
    return *canvas;
}

}  // namespace

// ================================================================ 启动

void FridgeApp::Run() {
    offline::InitJsonHooks();  // 先于任何 cJSON 调用
    gpio_deep_sleep_hold_dis();
    for (gpio_num_t pin : {ZECTRIX_NFC_POWER, ZECTRIX_AUDIO_PA, ZECTRIX_POWER_LED}) gpio_hold_dis(pin);

    const esp_sleep_wakeup_cause_t cause = esp_sleep_get_wakeup_cause();
    const uint64_t ext1 = cause == ESP_SLEEP_WAKEUP_EXT1 ? esp_sleep_get_ext1_wakeup_status() : 0;
    const bool ok_wake = (ext1 & (1ULL << ZECTRIX_BUTTON_OK)) != 0;

    // 第一件事：电池锁存（GPIO17）拉高，否则松开开机键就断电
    if (board_.InitMinimal() != ESP_OK) ESP_LOGE(kTag, "board init failed");
    RtcInit();
    NvsInit();
    pair::Load();
    ota_verify_ = ota::PendingVerify();
    if (ota_verify_) ESP_LOGW(kTag, "new firmware %s: confirming once the server answers", ota::Version());
    time_.ApplyTz(g_rtc.tz);
    keys_.Start(ok_wake && Keys::OkPressed());
    if (display_.Init() != ESP_OK) ESP_LOGE(kTag, "display init failed");
    UpdateStatus();

    auto* pack = static_cast<uint8_t*>(heap_caps_malloc(blobstore::kMaxData, MALLOC_CAP_SPIRAM));
    if (pack != nullptr) {
        const size_t n = blobstore::Read(blobstore::kGlyphs, pack, blobstore::kMaxData);
        if (n) glyphs_.Load(pack, n);
        heap_caps_free(pack);
    }

    if (!time_.Valid()) {  // 断电后冷启动：从 PCF8563 读回时间
        board_.InitPeripherals();
        time_.LoadFromRtc(board_.rtc());
    }
    ESP_LOGI(kTag, "wake cause %d ext1 0x%llx usb=%d time_valid=%d", cause, ext1, usb_, time_.Valid());

    if (!pair::Configured()) Unpaired();  // 通用固件还没和电脑配对：不知道连谁
    if (cause == ESP_SLEEP_WAKEUP_TIMER && !usb_) {
        ShortWake();
    }
    Interactive();
}

void FridgeApp::UpdateStatus() {
    const ZectrixPowerSnapshot s = board_.ReadPowerSnapshot();
    DeviceStatus st;
    st.battery = s.battery_valid ? s.battery_percent : -1;
    st.charging = s.charge.charging;
    net_.SetStatus(st);
    battery_ = st.battery;
    usb_ = s.charge.power_present;
    last_status_ms_ = NowMs();
}

// 用电池时定时醒来：走时 / 同步，然后接着睡；提醒到点或有人按键就转入交互模式
void FridgeApp::ShortWake() {
    if (AlarmDue()) return;  // Interactive() 会先响铃
    const int64_t now = time_.Now();
    const bool sync_due = !time_.Valid() || g_rtc.last_sync == 0 ||
                          now >= g_rtc.last_sync + g_rtc.sleep_s ||
                          LocalDay(now) != LocalDay(g_rtc.last_sync) ||
                          g_rtc.ticks_since_full >= kFullRefreshTicks;
    if (sync_due && EnsureOnline(12000)) {
        Sync(false);
    }
    ClockTick();
    if (Keys::AnyPressed() || AlarmDue() || !task_id_.empty()) return;  // 有提醒 / 查询结果：醒着去显示和朗读
    UpdateStatus();
    if (!usb_) Sleep();
}

// ================================================================ 联网和同步

bool FridgeApp::EnsureOnline(int timeout_ms) {
    net_.StartConnect(&g_rtc.wifi);
    if (!net_.WaitConnected(timeout_ms)) return false;
    if (!resolved_) {
        resolved_ = true;
        // 先用上次找到的地址，省掉 mDNS 查询（最多 2 秒）；连不上时 Rediscover() 再查
        if (!net_.UseCachedServer(g_rtc.server_ip)) {
            net_.ResolveServer(&g_rtc.server_ip);
            mdns_checked_ = true;
        }
    }
    online_ = true;
    return true;
}

// 用上次的地址连不上：这次醒来还没查过 mDNS 就查一次（电脑可能换了 IP）。地址变了返回 true
bool FridgeApp::Rediscover() {
    if (mdns_checked_ || !net_.Connected()) return false;
    mdns_checked_ = true;
    if (time_.Valid()) g_rtc.last_mdns = time_.Now();
    const std::string before = net_.server();
    net_.ResolveServer(&g_rtc.server_ip, /*skip_cached=*/true);
    return net_.server() != before;
}

void FridgeApp::SyncTime(const HttpResult& r) {
    const int64_t t = r.HeaderInt64("x-time", 0);
    if (t > 0) time_.SyncFromServer(t, board_.peripherals_ready() ? board_.rtc() : nullptr);
}

bool FridgeApp::FetchConfig(bool interactive, int timeout_ms, bool rediscover) {
    const int timeout = timeout_ms > 0 ? timeout_ms : kConfigTimeoutMs;
    HttpResult r;
    bool ok = net_.Get("/api/device/config", &r, timeout) && r.status == 200;
    if (!ok && r.status == 0 && rediscover && Rediscover()) {
        ok = net_.Get("/api/device/config", &r, timeout) && r.status == 200;
    }
    token_rejected_ = r.status == 401;
    if (!ok) {
        server_ok_ = false;
        if (r.status == 0 && net_.Connected()) MarkOffline();  // Wi-Fi 好好的，后端没回：电脑没开 / 后端没开
        return false;
    }
    server_ok_ = true;
    MarkOnline();
    if (ota_verify_) {  // 无线更新后的新固件连上后端了：确认，不再退回
        ota::MarkValid();
        ota_verify_ = false;
    }
    SyncTime(r);
    cJSON* root = cJSON_Parse(reinterpret_cast<const char*>(r.body));
    if (root == nullptr) return false;
    ota_offer_ = ota::Offer();
    const cJSON* upd = cJSON_GetObjectItem(root, "ota");
    if (cJSON_IsObject(upd)) {
        const cJSON* ver = cJSON_GetObjectItem(upd, "version");
        const cJSON* url = cJSON_GetObjectItem(upd, "url");
        const cJSON* sha = cJSON_GetObjectItem(upd, "sha256");
        const cJSON* size = cJSON_GetObjectItem(upd, "size");
        if (cJSON_IsString(ver) && cJSON_IsString(url) && cJSON_IsString(sha) && cJSON_IsNumber(size)) {
            ota_offer_.version = ver->valuestring;
            ota_offer_.url = url->valuestring;
            ota_offer_.sha256 = sha->valuestring;
            ota_offer_.size = static_cast<size_t>(size->valuedouble);
        }
    }
    auto num = [&](const char* k, int fallback) {
        const cJSON* v = cJSON_GetObjectItem(root, k);
        return cJSON_IsNumber(v) ? v->valueint : fallback;
    };
    g_rtc.sleep_s = std::max(60, num("sleep_seconds", g_rtc.sleep_s));
    g_rtc.poll_s = std::max(10, num("poll_seconds", g_rtc.poll_s));  // 有 Claude Code 在干活时后端给 15 秒
    g_rtc.clock_minutes = num("clock_minutes", g_rtc.clock_minutes);
    const int repeat = num("alarm_repeat_s", g_rtc.repeat_s);
    g_rtc.repeat_s = repeat <= 0 ? 0 : std::max(60, repeat);
    g_rtc.repeat_window_s = std::max(0, num("alarm_repeat_window_s", g_rtc.repeat_window_s));
    const cJSON* h24 = cJSON_GetObjectItem(root, "clock_24h");
    if (cJSON_IsBool(h24)) g_rtc.clock_24h = cJSON_IsTrue(h24);
    const cJSON* tz = cJSON_GetObjectItem(root, "tz");
    if (cJSON_IsString(tz) && std::strcmp(tz->valuestring, g_rtc.tz) != 0) {
        std::snprintf(g_rtc.tz, sizeof(g_rtc.tz), "%s", tz->valuestring);
        time_.ApplyTz(g_rtc.tz);
    }
    const cJSON* rect = cJSON_GetObjectItem(root, "patch_rect");
    if (cJSON_IsArray(rect) && cJSON_GetArraySize(rect) == 4) {
        int v[4];
        bool nums = true;
        for (int i = 0; i < 4; ++i) {
            const cJSON* e = cJSON_GetArrayItem(rect, i);
            nums = nums && cJSON_IsNumber(e);
            v[i] = nums ? e->valueint : 0;
        }
        // 后端给的区域要整个落在屏幕里（不可信的数据：越界的话后面按它拷贝会写出缓冲区）
        if (nums && Display::RectOk(v[0], v[1], v[2], v[3])) std::memcpy(patch_rect_, v, sizeof(v));
    }
    const cJSON* result = cJSON_GetObjectItem(root, "result");
    if (!busy_ && cJSON_IsString(result) && result->valuestring[0] && task_id_.empty()) {
        WatchTask(result->valuestring, 0, 15);  // 睡着时查好的联网结果：马上去取
    }
    // 离线包（null = 设置里关掉了离线模式）和中文字库的版本；老后端没有这两项
    const cJSON* off = cJSON_GetObjectItem(root, "offline");
    if (off != nullptr) {
        kit_known_ = true;
        const char* v = cJSON_IsObject(off) ? JStr(off, "v") : nullptr;
        kit_wanted_ = v ? v : "";
    }
    const char* font = JStr(root, "font");
    font_wanted_ = font ? font : "";
    const cJSON* gh = cJSON_GetObjectItem(root, "glyph_hash");
    const bool glyphs_changed = cJSON_IsString(gh) &&
                                (std::strcmp(gh->valuestring, g_rtc.glyph_hash) != 0 || !glyphs_.ready());
    if (interactive) {
        const cJSON* url = cJSON_GetObjectItem(root, "nfc_url");
        UpdateNfc(cJSON_IsString(url) ? url->valuestring : nullptr);
    }
    if (glyphs_changed) {
        std::snprintf(g_rtc.glyph_hash, sizeof(g_rtc.glyph_hash), "%s", gh->valuestring);
        cJSON_Delete(root);
        FetchGlyphs();
        return true;
    }
    cJSON_Delete(root);
    return true;
}

void FridgeApp::FetchGlyphs() {
    HttpResult r;
    if (net_.Get("/api/device/glyphs", &r) && r.status == 200 && glyphs_.Load(r.body, r.len)) {
        blobstore::Write(blobstore::kGlyphs, r.body, r.len);
        ESP_LOGI(kTag, "clock glyphs updated (%u bytes)", static_cast<unsigned>(r.len));
    } else {
        g_rtc.glyph_hash[0] = 0;
    }
}

bool FridgeApp::FetchAlarms() {
    HttpResult r;
    if (!net_.Get("/api/device/alarms", &r) || r.status != 200) return false;
    SyncTime(r);
    cJSON* root = cJSON_Parse(reinterpret_cast<const char*>(r.body));
    if (root == nullptr) return false;
    AlarmSlot fresh[kMaxAlarms] = {};
    int count = 0;
    const cJSON* list = cJSON_GetObjectItem(root, "alarms");
    const cJSON* it = nullptr;
    cJSON_ArrayForEach(it, list) {
        if (count >= kMaxAlarms) break;
        const cJSON* id = cJSON_GetObjectItem(it, "id");
        const cJSON* at = cJSON_GetObjectItem(it, "at");
        const cJSON* kind = cJSON_GetObjectItem(it, "kind");
        if (!cJSON_IsString(id) || !cJSON_IsNumber(at)) continue;
        AlarmSlot& s = fresh[count++];
        std::snprintf(s.id, sizeof(s.id), "%s", id->valuestring);
        s.at = static_cast<int64_t>(at->valuedouble);
        s.is_timer = cJSON_IsString(kind) && std::strcmp(kind->valuestring, "timer") == 0;
        const char* title = JStr(it, "title");
        if (title) std::snprintf(s.title, sizeof(s.title), "%s", cjk::TruncateUtf8(title, sizeof(s.title) - 1).c_str());
        for (int i = 0; i < g_rtc.alarm_count; ++i) {  // 已经响过的保留标记和再响的次数
            if (std::strcmp(g_rtc.alarms[i].id, s.id) == 0) {
                s.done = g_rtc.alarms[i].done;
                s.rings = g_rtc.alarms[i].rings;
            }
        }
    }
    cJSON_Delete(root);
    // 离线时加的提醒，那句话还没补交成功：留着，别被后端的列表冲掉
    if (offline::ItemCount() > 0) {
        for (int i = 0; i < g_rtc.alarm_count && count < kMaxAlarms; ++i) {
            if (std::strncmp(g_rtc.alarms[i].id, "off-", 4) == 0) fresh[count++] = g_rtc.alarms[i];
        }
    }
    std::memcpy(g_rtc.alarms, fresh, sizeof(fresh));
    g_rtc.alarm_count = count;
    return true;
}

void FridgeApp::QueueAck(const char* id, const char* action) {
    if (g_rtc.ack_count >= kMaxAcks) {
        std::memmove(&g_rtc.acks[0], &g_rtc.acks[1], sizeof(PendingAck) * (kMaxAcks - 1));
        g_rtc.ack_count = kMaxAcks - 1;
    }
    PendingAck& a = g_rtc.acks[g_rtc.ack_count++];
    std::snprintf(a.id, sizeof(a.id), "%s", id);
    std::snprintf(a.action, sizeof(a.action), "%s", action);
}

void FridgeApp::FlushAcks() {
    while (g_rtc.ack_count > 0 && net_.Connected()) {
        const PendingAck& a = g_rtc.acks[0];
        char body[96];
        std::snprintf(body, sizeof(body), "{\"id\":\"%s\",\"action\":\"%s\"}", a.id, a.action);
        HttpResult r;
        if (!net_.Post("/api/device/alarm/ack", reinterpret_cast<const uint8_t*>(body), std::strlen(body),
                       "application/json", nullptr, nullptr, &r, 10000) || r.status != 200) {
            return;
        }
        std::memmove(&g_rtc.acks[0], &g_rtc.acks[1], sizeof(PendingAck) * (kMaxAcks - 1));
        --g_rtc.ack_count;
    }
}

bool FridgeApp::Sync(bool interactive) {
    // 已经知道后端连不上：短超时试探一下，mDNS 隔几分钟才重查（醒着时每 30 秒试一次，别让按键等太久）
    const bool known = OfflineKnown();
    const bool mdns_due = !known || !time_.Valid() || time_.Now() - g_rtc.last_mdns >= kMdnsRecheckS;
    if (known && mdns_due) mdns_checked_ = false;
    if (!FetchConfig(interactive, known ? kOfflineProbeMs : 0, mdns_due)) {
        if (interactive && token_rejected_) {
            static bool shown = false;  // 只提示一次，别每 20 秒重试都全刷
            if (!shown) ShowFullMessage("KEY REJECTED", net_.server().c_str(), "Pair again: USB + \"Pair device\"");
            shown = true;
        } else if (interactive && OfflineKnown() && view_ == View::kScreen && !busy_ && !showing_cached_ &&
                   ShowCachedScreen()) {
            // 电脑不在线：换成缓存的这一页，页脚写“电脑离线”
        } else if (interactive && !display_.HasBase()) {
            ShowFullMessage("SERVER UNREACHABLE", net_.server().c_str(), "Is the PC backend running?");
        }
        return false;
    }
    // 同步中途有人按键（比如醒来后马上按住说话）：先回去处理按键，没做完的稍后定时同步会补上
    if (interactive && keys_.Pending()) return true;
    if (interactive) LoadPatches(true);
    FlushOutbox();  // 先补交离线时说的话（里面加的提醒），再送按键确认、刷新提醒列表
    FlushAcks();
    FetchAlarms();
    if (interactive && keys_.Pending()) return true;
    if (!busy_ && view_ == View::kScreen) {
        FetchAndShow(g_rtc.ticks_since_full >= kFullRefreshTicks);
    }
    g_rtc.last_sync = time_.Now();
    UpdateOfflineKit();
    if (interactive) UpdateFont();
    MaybeUpdate(interactive);
    return true;
}

// ================================================================ 电脑不在线

bool FridgeApp::OfflineKnown() const { return !server_ok_ && g_rtc.offline_since != 0; }

void FridgeApp::MarkOffline() {
    if (g_rtc.offline_since != 0) return;
    g_rtc.offline_since = time_.Valid() ? time_.Now() : 1;
    ESP_LOGW(kTag, "backend unreachable (%s)", offline::Ready() ? "will talk to DeepSeek directly" : "no offline kit");
}

void FridgeApp::MarkOnline() {
    if (g_rtc.offline_since != 0) ESP_LOGI(kTag, "backend is reachable again");
    g_rtc.offline_since = 0;
}

bool FridgeApp::FlushOutbox() {
    if (offline::ItemCount() == 0) return true;
    const std::string body = offline::SyncBody();
    HttpResult r;
    if (!net_.Post("/api/device/offline/sync", reinterpret_cast<const uint8_t*>(body.data()), body.size(),
                   "application/json", nullptr, nullptr, &r, 30000) || r.status != 200) {
        ESP_LOGW(kTag, "offline items not delivered (status %d)", r.status);
        return false;
    }
    std::vector<std::string> done;
    cJSON* root = cJSON_Parse(reinterpret_cast<const char*>(r.body));
    const cJSON* it = nullptr;
    cJSON_ArrayForEach(it, cJSON_GetObjectItem(root, "applied")) {
        if (cJSON_IsString(it)) done.emplace_back(it->valuestring);
    }
    const cJSON* off = cJSON_GetObjectItem(root, "offline");  // 补交后数据变了，离线包也跟着变
    if (off != nullptr) {
        kit_known_ = true;
        const char* v = cJSON_IsObject(off) ? JStr(off, "v") : nullptr;
        kit_wanted_ = v ? v : "";
    }
    cJSON_Delete(root);
    offline::DropItems(done);
    ESP_LOGI(kTag, "%u offline items delivered", static_cast<unsigned>(done.size()));
    return offline::ItemCount() == 0;
}

// NOTE4 移动工作助手不用离线模式：后端（或者冒充后端的人）给什么离线包都不装——包里的“DeepSeek 地址”
// 可以指向别人的服务器，电脑不在时录音就发过去了。以前存过的连 key 一起删掉（每次开机查一次）。
void FridgeApp::UpdateOfflineKit() {
    static bool checked = false;
    if (checked) return;
    checked = true;
    offline::Remove();
}

// 中文字库约 1 MB，只在醒着时取一次（失败了十分钟后再试）
void FridgeApp::UpdateFont() {
    static int64_t last_try = -1;
    if (font_wanted_.empty() || font_wanted_ == cjk::Version() || busy_) return;
    if (last_try >= 0 && NowMs() - last_try < 10 * 60 * 1000) return;
    if (!usb_ && battery_ >= 0 && battery_ < 20) return;
    last_try = NowMs();
    ESP_LOGI(kTag, "downloading the Chinese font pack");
    HttpResult r;
    if (net_.Get("/api/device/offline/font", &r, 60000) && r.status == 200) {
        const std::string v = r.Header("x-font-hash");
        cjk::Install(r.body, r.len, v.empty() ? font_wanted_ : v);
    }
}

void FridgeApp::SyncAlarmsQuick() {
    if (!server_ok_ || !net_.Connected()) return;
    FlushOutbox();
    FlushAcks();
    FetchAlarms();
}

// 后端给的页面存一份，电脑不在线时翻页看（老后端不给字库版本，也就不存）
void FridgeApp::CacheFrame(const uint8_t* frame, bool has_clock, const std::string& hash) {
    if (font_wanted_.empty() || hash.empty() || g_rtc.screen < 0 || g_rtc.screen >= store::kMaxFrames ||
        !time_.Valid()) {
        return;
    }
    const int64_t now = time_.Now();
    store::FrameInfo old;
    if (store::PeekFrame(g_rtc.screen, &old) && LocalDay(old.saved_at) == LocalDay(now)) {
        if (hash == old.hash) return;
        // 首页（时钟每次都不一样）和 Claude 页（一直在变）一小时存一次，其他页内容变了最多十分钟存一次
        const int64_t every = (has_clock || sticky_) ? kFrameCacheEveryS : kFrameCacheMinS;
        if (now - old.saved_at < every) return;
    }
    store::FrameInfo info;
    info.saved_at = now;
    std::snprintf(info.hash, sizeof(info.hash), "%s", hash.c_str());
    info.has_clock = has_clock;
    store::SaveFrame(g_rtc.screen, frame, info);
}

bool FridgeApp::ShowCachedScreen() {
    static uint8_t* buf = nullptr;
    if (buf == nullptr) buf = static_cast<uint8_t*>(heap_caps_malloc(Display::kFrameBytes, MALLOC_CAP_SPIRAM));
    if (buf == nullptr) return false;
    store::FrameInfo info;
    if (!store::LoadFrame(g_rtc.screen, buf, &info)) {
        if (g_rtc.screen == 0 || !store::LoadFrame(0, buf, &info)) return false;
        g_rtc.screen = 0;
    }
    ZectrixCanvas& c = SharedCanvas();
    std::memcpy(c.data(), buf, Display::kFrameBytes);
    const bool clock = info.has_clock && glyphs_.ready() && time_.Valid() && g_rtc.clock_minutes > 0;
    std::string text;
    if (clock) {
        text = time_.ClockText(g_rtc.clock_24h, time_.Now());
        OverlayClock(c.data(), text);
    }
    DrawOfflineFooter(c, info.saved_at);
    if (display_.Show(c.data(), !base_real_) != ESP_OK) return false;
    base_real_ = true;
    if (display_.last_was_full()) g_rtc.ticks_since_full = 0;
    view_ = View::kScreen;
    g_rtc.clock_on_screen = clock;
    std::snprintf(g_rtc.clock_text, sizeof(g_rtc.clock_text), "%s", text.c_str());
    g_rtc.frame_hash[0] = 0;  // 电脑回来后整页换成新的
    showing_cached_ = true;
    anim_n_ = 0;
    sticky_ = false;
    return true;
}

void FridgeApp::DrawOfflineFooter(ZectrixCanvas& c, int64_t saved_at) {
    c.FillRect(0, kFooterY + 1, 400, 300 - kFooterY - 1, false);
    c.Line(0, kFooterY, 399, kFooterY);
    std::string when;
    if (saved_at > 0 && time_.Valid()) {
        if (LocalDay(saved_at) == LocalDay(time_.Now())) {
            when = time_.ClockText(true, saved_at);
        } else {
            const time_t t = static_cast<time_t>(saved_at);
            tm lt = {};
            localtime_r(&t, &lt);
            when = std::to_string(lt.tm_mon + 1) + "月" + std::to_string(lt.tm_mday) + "日";
        }
    }
    if (cjk::Ready()) {
        std::string text = "电脑离线";
        if (!when.empty()) text += " · 页面是 " + when + " 的";
        text += offline::Ready() ? " · 照常按住说话" : " · 只能走时、响铃";
        const int y = kFooterY + (300 - kFooterY - cjk::Height(cjk::kSmall)) / 2;
        cjk::Draw(c, std::max(0, (400 - cjk::Width(text, cjk::kSmall)) / 2), y, text, cjk::kSmall);
    } else {
        const std::string text = "PC offline" + (when.empty() || when.find(':') == std::string::npos ? std::string()
                                                                                                   : " - page from " + when);
        c.TextCentered(kFooterY + 7, text.c_str(), 1);
    }
}

std::string FridgeApp::NowText() const {
    static const char* const kWeek[] = {"日", "一", "二", "三", "四", "五", "六"};
    const time_t t = static_cast<time_t>(time_.Now());
    tm lt = {};
    localtime_r(&t, &lt);
    char buf[64];
    std::snprintf(buf, sizeof(buf), "%04d-%02d-%02d %02d:%02d（周%s）", lt.tm_year + 1900, lt.tm_mon + 1, lt.tm_mday,
                  lt.tm_hour, lt.tm_min, kWeek[lt.tm_wday % 7]);
    return buf;
}

// 后端推送了新固件：下载、校验、写进另一个程序槽，然后重启进新固件。
// 只在闲着的时候做（不在录音、读回复、等查询结果，也没有没送出去的提醒确认——重启会丢掉 RTC 内存）；
// 不插 USB 时电量要够。失败了这次醒来就不再试，下次同步再说（同一版本最多试 ota::kMaxTries 次）。
void FridgeApp::MaybeUpdate(bool interactive) {
    if (!ota_offer_.valid() || !ota::IsNewer(ota_offer_.version)) return;  // 只升级，不降级
    if (busy_ || voice_.recording() || Speaking() || !task_id_.empty() || g_rtc.ack_count > 0) return;
    if (view_ != View::kScreen || (interactive && keys_.Pending()) || !net_.Connected()) return;
    UpdateStatus();
    if (!usb_ && battery_ < ota::kMinBattery) {
        ESP_LOGW(kTag, "firmware %s available, battery %d%% too low", ota_offer_.version.c_str(), battery_);
        return;
    }
    if (!ota::ShouldTry(ota_offer_.version)) return;
    busy_ = true;
    ShowBarMessage("Updating firmware - do not power off");
    const bool installed = ota::Install(net_, ota_offer_);
    ESP_LOGI(kTag, "main stack headroom %u bytes", static_cast<unsigned>(uxTaskGetStackHighWaterMark(nullptr)));
    if (installed) {
        display_.PowerOff();
        net_.Stop();
        esp_restart();  // 电池锁存脚是 hold 住的，软件重启不断电
    }
    ota_offer_ = ota::Offer();
    busy_ = false;
    FetchAndShow(true);  // 把状态条那行换回原来的画面
}

void FridgeApp::LoadPatches(bool fetch) {
    const size_t len = static_cast<size_t>(patch_rect_[2]) * patch_rect_[3] / 8;  // patch_rect_ 已检查过在屏幕内
    const struct { const char* kind; blobstore::Slot slot; uint8_t** dst; } items[] = {
        {"listening", blobstore::kPatchListen, &patch_listen_},
        {"thinking", blobstore::kPatchThink, &patch_think_},
    };
    for (const auto& it : items) {
        // 按整屏大小分配：/config 之后可能换一个更大的区域，缓冲区不能比 len 小
        if (*it.dst == nullptr) *it.dst = static_cast<uint8_t*>(heap_caps_malloc(Display::kFrameBytes, MALLOC_CAP_SPIRAM));
        if (*it.dst == nullptr) continue;
        bool have = blobstore::Read(it.slot, *it.dst, len) == len;
        HttpResult r;
        const std::string path = std::string("/api/device/patch/") + it.kind;
        if (fetch && net_.Get(path, &r) && r.status == 200 && r.len == len &&
            (!have || std::memcmp(r.body, *it.dst, len) != 0)) {
            std::memcpy(*it.dst, r.body, len);
            blobstore::Write(it.slot, *it.dst, len);
            have = true;
        }
        if (!have) {
            heap_caps_free(*it.dst);
            *it.dst = nullptr;
        }
    }
}

void FridgeApp::UpdateNfc(const char* url) {
    if (url == nullptr || board_.nfc() == nullptr) return;
    nvs_handle_t nvs;
    if (nvs_open(kNvsNs, NVS_READWRITE, &nvs) != ESP_OK) return;
    char old[160] = {};
    size_t sz = sizeof(old);
    if (nvs_get_str(nvs, "nfc_url", old, &sz) != ESP_OK || std::strcmp(old, url) != 0) {
        if (board_.nfc()->WriteUriNdef(url) == ESP_OK) {
            nvs_set_str(nvs, "nfc_url", url);
            nvs_commit(nvs);
            ESP_LOGI(kTag, "NFC URL updated");
        }
    }
    nvs_close(nvs);
}

// ================================================================ 画面

void FridgeApp::OverlayClock(uint8_t* frame, const std::string& text) {
    if (!glyphs_.ready() || glyphs_.RectBytes() > kClockRectMax) return;
    static uint8_t rect[kClockRectMax];
    glyphs_.Render(text, rect);
    const int wb = glyphs_.w() / 8;
    for (int row = 0; row < glyphs_.h(); ++row) {
        std::memcpy(frame + (glyphs_.y() + row) * (Display::kW / 8) + glyphs_.x() / 8, rect + row * wb, wb);
    }
}

bool FridgeApp::FetchAndShow(bool force_full) {
    if (!net_.Connected()) return false;
    char path[128];
    const bool send_have = base_real_ && display_.HasBase() && !force_full && g_rtc.frame_hash[0];
    if (view_ == View::kVoice) {
        std::snprintf(path, sizeof(path), "/api/device/frame?view=voice");
    } else if (send_have) {
        std::snprintf(path, sizeof(path), "/api/device/frame?screen=%d&have=%s", g_rtc.screen, g_rtc.frame_hash);
    } else {
        std::snprintf(path, sizeof(path), "/api/device/frame?screen=%d", g_rtc.screen);
    }
    HttpResult r;
    if (!net_.Get(path, &r, 8000)) {
        server_ok_ = false;
        if (r.connect_failed && net_.Connected()) MarkOffline();
        return false;
    }
    server_ok_ = true;
    MarkOnline();
    SyncTime(r);
    if (view_ == View::kScreen) {
        g_rtc.screens = std::max(1, r.HeaderInt("x-screens", g_rtc.screens));
        g_rtc.screen = r.HeaderInt("x-screen", g_rtc.screen);
    }
    if (r.status == 304) {
        if (view_ == View::kScreen) UpdateAnim(r, false);
        return true;
    }
    if (r.status != 200 || r.len != Display::kFrameBytes) {
        ESP_LOGW(kTag, "bad frame response %d (%u bytes)", r.status, static_cast<unsigned>(r.len));
        return false;
    }
    const std::string hash = r.Header("x-frame-hash");
    // 有本地走时的画面：时钟区域换成设备自己算的时间（字模和服务器一致）
    const bool has_clock = view_ == View::kScreen && !r.Header("x-clock").empty() && glyphs_.ready() &&
                           time_.Valid() && g_rtc.clock_minutes > 0;
    esp_err_t err = ESP_OK;
    if ((!display_.HasBase() || !base_real_) && !force_full && !hash.empty() && hash == g_rtc.frame_hash) {
        // 屏幕上就是这帧（深睡前显示的）：只设基准，不刷新
        if (has_clock && g_rtc.clock_on_screen) OverlayClock(r.body, g_rtc.clock_text);
        display_.SetBase(r.body);
    } else {
        std::string text;
        if (has_clock) {
            text = time_.ClockText(g_rtc.clock_24h, time_.Now());
            OverlayClock(r.body, text);
        }
        err = display_.Show(r.body, force_full || !base_real_);
        if (err == ESP_OK) {
            std::snprintf(g_rtc.clock_text, sizeof(g_rtc.clock_text), "%s", text.c_str());
            if (display_.last_was_full()) g_rtc.ticks_since_full = 0;
        }
    }
    if (err == ESP_OK) {
        base_real_ = true;
        showing_cached_ = false;
        g_rtc.clock_on_screen = has_clock;
        std::snprintf(g_rtc.frame_hash, sizeof(g_rtc.frame_hash), "%s", hash.c_str());
    } else {
        g_rtc.frame_hash[0] = 0;
    }
    if (view_ == View::kScreen) {
        UpdateAnim(r, err == ESP_OK);
        if (err == ESP_OK) CacheFrame(r.body, !r.Header("x-clock").empty(), hash);
    } else {
        sticky_ = false;
    }
    return err == ESP_OK;
}

// 读帧头里的动画说明；状态变了（帧的 hash 变了）就下载新帧，并让动画动一阵
void FridgeApp::UpdateAnim(const HttpResult& r, bool shown_new) {
    sticky_ = r.HeaderInt("x-sticky", 0) == 1;
    const std::string spec = r.Header("x-anim");
    int x = 0, y = 0, w = 0, h = 0, n = 0, ms = 0;
    if (spec.empty() || std::sscanf(spec.c_str(), "%d,%d,%d,%d,%d,%d", &x, &y, &w, &h, &n, &ms) != 6 || n < 2 ||
        n > 8 || !Display::RectOk(x, y, w, h)) {
        anim_n_ = 0;
        return;
    }
    const std::string hash = r.Header("x-anim-hash");
    const size_t len = static_cast<size_t>(w / 8) * h * n;
    if (hash != anim_hash_ || anim_frames_ == nullptr || len != anim_len_) {  // 尺寸变了也重新下（旧帧不够长）
        if (!interactive_) {  // 短唤醒马上又睡，不动画，也不用下载
            anim_n_ = 0;
            return;
        }
        HttpResult a;
        char path[48];
        std::snprintf(path, sizeof(path), "/api/device/anim?screen=%d", g_rtc.screen);
        if (!net_.Get(path, &a, 8000) || a.status != 200 || a.len != len) {
            anim_n_ = 0;
            return;
        }
        heap_caps_free(anim_frames_);
        anim_frames_ = a.Release();
        anim_len_ = len;
        anim_hash_ = hash;
        anim_until_ms_ = NowMs() + kAnimWindowMs;
    }
    anim_rect_[0] = x;
    anim_rect_[1] = y;
    anim_rect_[2] = w;
    anim_rect_[3] = h;
    anim_n_ = n;
    anim_ms_ = std::max(500, ms);
    anim_screen_ = g_rtc.screen;
    if (shown_new) {  // 新画面上画的是第 0 帧
        anim_idx_ = 1;
        anim_next_ms_ = NowMs() + anim_ms_;
    }
}

void FridgeApp::AnimTick(int64_t now) {
    if (anim_n_ < 2 || anim_frames_ == nullptr || view_ != View::kScreen || g_rtc.screen != anim_screen_ ||
        !display_.HasBase() || now < anim_next_ms_) {
        return;
    }
    anim_next_ms_ = now + anim_ms_;
    const bool moving = now < std::max(anim_until_ms_, last_activity_ms_ + kAnimWindowMs);
    const int i = anim_idx_ % anim_n_;
    if (!moving && i == 0) return;  // 动够了：停在第 0 帧（和服务器给的画面一致）
    const size_t frame_len = static_cast<size_t>(anim_rect_[2] / 8) * anim_rect_[3];
    display_.ShowPatch(anim_frames_ + i * frame_len, anim_rect_[0], anim_rect_[1], anim_rect_[2], anim_rect_[3]);
    ++anim_idx_;
}

// 睡前把小人放回第 0 帧：醒来后设备按服务器画面当基准局刷，两边要一致
void FridgeApp::AnimRestore() {
    if (anim_n_ < 2 || anim_frames_ == nullptr || view_ != View::kScreen || g_rtc.screen != anim_screen_ ||
        !display_.HasBase() || anim_idx_ % anim_n_ == 0) {
        return;
    }
    display_.ShowPatch(anim_frames_, anim_rect_[0], anim_rect_[1], anim_rect_[2], anim_rect_[3]);
    anim_idx_ = 0;
}

void FridgeApp::ClockTick() {
    if (!g_rtc.clock_on_screen || view_ != View::kScreen || !glyphs_.ready() || !time_.Valid() ||
        g_rtc.clock_minutes <= 0 || busy_) {
        return;
    }
    const std::string text = time_.ClockText(g_rtc.clock_24h, time_.Now());
    if (text == g_rtc.clock_text) return;
    static uint8_t frame[Display::kFrameBytes];
    if (!display_.HasBase()) {
        // 深睡醒来只为走时：基准只需要时钟区域是对的（局刷只碰这一块）
        std::memset(frame, 0xFF, sizeof(frame));
        OverlayClock(frame, g_rtc.clock_text);
        display_.SetBase(frame);
        base_real_ = false;
    }
    if (glyphs_.RectBytes() > kClockRectMax) return;
    static uint8_t rect[kClockRectMax];
    glyphs_.Render(text, rect);
    if (display_.ShowPatch(rect, glyphs_.x(), glyphs_.y(), glyphs_.w(), glyphs_.h()) == ESP_OK) {
        std::snprintf(g_rtc.clock_text, sizeof(g_rtc.clock_text), "%s", text.c_str());
        ++g_rtc.ticks_since_full;
    }
}

void FridgeApp::GoToScreen(int screen) {
    view_ = View::kScreen;
    g_rtc.screen = screen;
    if (OfflineKnown() && ShowCachedScreen()) return;  // 电脑不在线：看缓存的页面，不去等后端
    if (FetchAndShow()) return;
    if (OfflineKnown() && ShowCachedScreen()) return;  // 刚发现电脑不在线
    if (!net_.Connected()) {
        if (g_rtc.offline_since != 0 && ShowCachedScreen()) return;
        ShowBarMessage(net_.wifi_failed() ? "No Wi-Fi - hold UP 3s to set up" : "Offline - waiting for Wi-Fi");
    }
}

void FridgeApp::ShowFullMessage(const char* title, const char* line1, const char* line2) {
    ZectrixCanvas& c = SharedCanvas();
    c.Clear(true);
    c.FillRect(0, 0, 400, 40, true);
    c.Text(12, 12, "NOTE4 ASSISTANT", 1, true);
    c.TextCentered(90, title, 2);
    if (line1) c.TextCentered(150, line1, 1);
    if (line2) c.TextCentered(180, line2, 1);
    c.TextCentered(262, "Hold OK to talk - Hold DOWN 3s to power off", 1);
    if (display_.Show(c.data(), true) == ESP_OK) base_real_ = true;
    g_rtc.frame_hash[0] = 0;
    g_rtc.clock_on_screen = 0;
}

void FridgeApp::ShowBarMessage(const char* text) {
    if (!display_.HasBase()) {
        ShowFullMessage(text, nullptr, nullptr);
        return;
    }
    const int y = patch_rect_[1];
    const int h = patch_rect_[3];
    ZectrixCanvas& c = SharedCanvas();
    c.Clear(true);
    c.FillRect(0, y, 400, h, true);
    c.TextCentered(y + (h - 16) / 2, text, 1, true);
    display_.ShowPatch(c.data() + y * (400 / 8), 0, y, 400, h);
    g_rtc.frame_hash[0] = 0;
}

// ================================================================ 提醒

bool FridgeApp::AlarmDue() const {
    if (!time_.Valid()) return false;
    const int64_t now = time_.Now();
    for (int i = 0; i < g_rtc.alarm_count; ++i) {
        if (!g_rtc.alarms[i].done && DueAt(g_rtc.alarms[i]) <= now + 1) return true;
    }
    return false;
}

void FridgeApp::CheckAlarms() {
    if (!time_.Valid() || busy_ || voice_.recording()) return;
    const int64_t now = time_.Now();
    for (int i = 0; i < g_rtc.alarm_count; ++i) {
        if (g_rtc.alarms[i].done || DueAt(g_rtc.alarms[i]) > now + 1) continue;
        if (g_rtc.alarms[i].rings > 0) {
            // 再响之前先问一下后端：可能已经说过“做完了”、在网页 / 小程序里勾掉了。连不上就照样响
            char id[sizeof(AlarmSlot::id)];
            std::memcpy(id, g_rtc.alarms[i].id, sizeof(id));
            if (!OfflineKnown() && EnsureOnline(5000)) {
                if (!server_ok_) FetchConfig(false, 3000, false);
                SyncAlarmsQuick();
            }
            int found = -1;
            for (int j = 0; j < g_rtc.alarm_count; ++j) {
                if (std::strcmp(g_rtc.alarms[j].id, id) == 0) found = j;
            }
            if (found < 0) {
                ESP_LOGI(kTag, "%s was confirmed elsewhere, not ringing again", id);
                return;  // 下一圈再看别的
            }
            i = found;
            if (g_rtc.alarms[i].done || DueAt(g_rtc.alarms[i]) > time_.Now() + 1) return;
        }
        Ring(i);
        return;
    }
}

void FridgeApp::Ring(int idx) {
    AlarmSlot alarm = g_rtc.alarms[idx];
    g_rtc.alarms[idx].done = 1;  // 先标记，避免重复响
    busy_ = true;
    ESP_LOGI(kTag, "ring %s (repeat %d)", alarm.id, alarm.rings);
    board_.SetPowerLed(true);
    voice_.Beep(1500, 120);

    bool shown = false;
    int16_t* speech = nullptr;  // 提醒语音留一份，响铃期间隔一会儿再说一遍
    size_t speech_samples = 0;
    const bool local_only = std::strncmp(alarm.id, "off-", 4) == 0;  // 离线时加的，后端还不知道
    if (!local_only && !OfflineKnown() && EnsureOnline(4000)) {
        char path[112];
        std::snprintf(path, sizeof(path), "/api/device/frame?view=alarm&alarm=%s&ring=%d", alarm.id, alarm.rings);
        HttpResult r;
        if (net_.Get(path, &r, 5000) && r.status == 200 && r.len == Display::kFrameBytes) {
            SyncTime(r);
            shown = display_.Show(r.body, !base_real_) == ESP_OK;
            if (shown) base_real_ = true;
        } else if (r.connect_failed && net_.Connected()) {
            MarkOffline();
        }
        HttpResult a;
        std::snprintf(path, sizeof(path), "/api/device/alarm/%s/audio", alarm.id);
        if (shown && net_.Get(path, &a, 20000) && a.status == 200 && a.len >= 2) {
            const size_t samples = a.len / 2;
            speech = static_cast<int16_t*>(heap_caps_malloc(samples * 2, MALLOC_CAP_SPIRAM));
            if (speech != nullptr) {
                std::memcpy(speech, a.body, samples * 2);
                speech_samples = samples;
            }
            voice_.PlayAsync(reinterpret_cast<int16_t*>(a.Release()), samples);
        }
    }
    if (!shown) shown = ShowLocalAlarm(alarm.title, alarm.at, alarm.is_timer, alarm.rings);
    if (!shown) {
        const std::string t = time_.ClockText(true, alarm.at);
        ShowFullMessage(alarm.is_timer ? "TIMER DONE" : "REMINDER", t.c_str(),
                        alarm.is_timer ? "Press any key" : "OK = done   DOWN = snooze   UP = close");
    }
    if (speech == nullptr && alarm.title[0] && offline::Ready() && EnsureOnline(4000)) {
        // 后端不在：直接找 DeepSeek 合成“提醒：…”
        const offline::Kit& kit = offline::Get();
        Cloud cloud(kit.host, kit.key);
        const std::string text = alarm.is_timer ? std::string(alarm.title) : std::string("提醒：") + alarm.title;
        int16_t* pcm = nullptr;
        size_t samples = 0;
        if (cloud.Tts(kit.tts, text, kit.voice, &pcm, &samples)) {
            speech = pcm;
            speech_samples = samples;
            auto* copy = static_cast<int16_t*>(heap_caps_malloc(samples * 2, MALLOC_CAP_SPIRAM));
            if (copy != nullptr) {
                std::memcpy(copy, pcm, samples * 2);
                voice_.PlayAsync(copy, samples);
            }
        }
    }
    g_rtc.frame_hash[0] = 0;
    g_rtc.clock_on_screen = 0;

    const char* action = nullptr;
    const int64_t start = NowMs();
    int64_t next_beep = NowMs() + 1500;
    int64_t next_speech = start + kSpeechEveryMs;
    bool led = true;
    while (NowMs() - start < kRingSeconds * 1000LL) {
        KeyMsg m;
        if (keys_.Wait(&m, pdMS_TO_TICKS(150))) {
            if (alarm.is_timer) {
                if (m.event == KeyEvent::kOkUp || m.event == KeyEvent::kUp || m.event == KeyEvent::kDown) {
                    action = "dismiss";
                    break;
                }
            } else if (m.event == KeyEvent::kOkUp) {
                action = "done";
                break;
            } else if (m.event == KeyEvent::kDown) {
                action = "snooze";
                break;
            } else if (m.event == KeyEvent::kUp) {
                action = "dismiss";
                break;
            }
        }
        if (speech != nullptr && NowMs() >= next_speech && !voice_.playing() &&
            NowMs() - start < kRingSeconds * 1000LL - 5000) {
            auto* copy = static_cast<int16_t*>(heap_caps_malloc(speech_samples * 2, MALLOC_CAP_SPIRAM));
            if (copy != nullptr) {
                std::memcpy(copy, speech, speech_samples * 2);
                voice_.PlayAsync(copy, speech_samples);
            }
            next_speech = NowMs() + kSpeechEveryMs;
            next_beep = NowMs() + 1500;  // 说完再嘀
            continue;
        }
        if (NowMs() >= next_beep && !voice_.playing()) {
            led = !led;
            board_.SetPowerLed(led);
            for (int i = 0; i < 3; ++i) {
                voice_.Beep(1800, 90);
                vTaskDelay(pdMS_TO_TICKS(60));
            }
            next_beep = NowMs() + 1800;
        }
    }
    voice_.WaitPlayback(pdMS_TO_TICKS(5000));
    heap_caps_free(speech);
    board_.SetPowerLed(false);
    if (action == nullptr && !alarm.is_timer && g_rtc.repeat_s > 0 && time_.Valid()) {
        // 没人按键：过 repeat_s 再响（醒来晚了的话跳到下一个还没过去的点），最多到过点 repeat_window_s
        const int64_t now = time_.Now();
        int n = alarm.rings + 1;
        while (n < 255 && alarm.at + static_cast<int64_t>(n) * g_rtc.repeat_s <= now) ++n;
        const int64_t next = alarm.at + static_cast<int64_t>(n) * g_rtc.repeat_s;
        if (n < 255 && next <= alarm.at + g_rtc.repeat_window_s && idx < g_rtc.alarm_count &&
            std::strcmp(g_rtc.alarms[idx].id, alarm.id) == 0) {
            g_rtc.alarms[idx].rings = static_cast<uint8_t>(n);
            g_rtc.alarms[idx].done = 0;
            ESP_LOGI(kTag, "%s not confirmed, ringing again in %lld s", alarm.id, static_cast<long long>(next - now));
        }
    }
    if (action != nullptr) {
        QueueAck(alarm.id, action);
        SyncAlarmsQuick();  // 稍后提醒会产生新的提醒时间
        if (local_only && std::strcmp(action, "snooze") == 0 && time_.Valid() && idx < g_rtc.alarm_count &&
            std::strcmp(g_rtc.alarms[idx].id, alarm.id) == 0) {
            // 离线时加的提醒按了“稍后”：后端不知道这件事，设备自己过 10 分钟再响
            g_rtc.alarms[idx].at = time_.Now() + 600;
            g_rtc.alarms[idx].rings = 0;
            g_rtc.alarms[idx].done = 0;
        }
    }
    busy_ = false;
    last_activity_ms_ = NowMs();
    view_ = View::kScreen;
    if (OfflineKnown() || !net_.Connected()) {
        ShowCachedScreen();
    } else {
        FetchAndShow();
    }
}

bool FridgeApp::ShowLocalAlarm(const std::string& title, int64_t at, bool is_timer, int rings) {
    if (!cjk::Ready()) return false;
    ZectrixCanvas& c = SharedCanvas();
    c.Clear(true);
    c.FillRect(0, 0, 400, 64, true);
    const std::string head = is_timer ? "计时结束" : rings ? "第 " + std::to_string(rings + 1) + " 次提醒" : "提醒";
    const int hy = (64 - cjk::Height(cjk::kLarge)) / 2;
    cjk::Draw(c, 14, hy, head, cjk::kLarge, true);
    const std::string t = time_.ClockText(g_rtc.clock_24h, at);
    cjk::Draw(c, 386 - cjk::Width(t, cjk::kLarge), hy, t, cjk::kLarge, true);
    int y = 84;
    const std::string body = title.empty() ? (is_timer ? "时间到了" : "提醒") : title;
    for (const std::string& line : cjk::Wrap(body, cjk::kLarge, 372, 5)) {
        cjk::Draw(c, 14, y, line, cjk::kLarge);
        y += cjk::LineHeight(cjk::kLarge);
    }
    if (!is_timer) {  // 和 Ring() 里一样算还会不会再响（次数上限由后端的 alarm_repeat_window_s 决定）
        const bool again = g_rtc.repeat_s > 0 && static_cast<int64_t>(rings + 1) * g_rtc.repeat_s <= g_rtc.repeat_window_s;
        const std::string note = again ? "不按键确认的话，" + std::to_string(g_rtc.repeat_s / 60) + " 分钟后再提醒"
                                 : rings ? std::string("这是最后一次，不确认就先不提醒了（待办还在）")
                                         : std::string();
        if (!note.empty()) cjk::Draw(c, (400 - cjk::Width(note, cjk::kSmall)) / 2, 238, note, cjk::kSmall);
    }
    c.Line(0, kFooterY, 399, kFooterY);
    const std::string hint = is_timer ? "按任意键关闭" : "圆键 完成    ▼ 稍后提醒    ▲ 关闭";
    cjk::Draw(c, (400 - cjk::Width(hint, cjk::kSmall)) / 2, kFooterY + 6, hint, cjk::kSmall);
    const bool ok = display_.Show(c.data(), !base_real_) == ESP_OK;
    if (ok) base_real_ = true;
    showing_cached_ = false;
    return ok;
}

int64_t FridgeApp::NextWake() const {
    const int64_t now = time_.Now();
    int64_t wake = (g_rtc.last_sync ? g_rtc.last_sync : now) + g_rtc.sleep_s;
    if (time_.Valid()) {
        if (g_rtc.clock_on_screen && g_rtc.clock_minutes > 0 && glyphs_.ready()) {
            wake = std::min(wake, time_.NextTick(g_rtc.clock_minutes));
        }
        if (g_rtc.clock_on_screen) wake = std::min(wake, time_.NextMidnight());  // 日期、农历、今天的安排要换
        for (int i = 0; i < g_rtc.alarm_count; ++i) {
            if (!g_rtc.alarms[i].done) wake = std::min(wake, DueAt(g_rtc.alarms[i]));
        }
    }
    return std::max(wake, now + 2);
}

// ================================================================ 语音

void FridgeApp::StartTalk() {
    if (busy_ || !voice_.ready() || voice_.recording()) return;
    talk_pressed_ms_ = NowMs();
    voice_.StopPlayback();  // 正在读回复（或者还在取回复语音）：马上停下来听你说，不用等读完
    voice_.Beep(1200, 70);
    board_.SetPowerLed(true);
    voice_.StartRecording();
    talk_started_ms_ = NowMs();
    listen_patch_pending_ = true;  // 按住超过 PTT_MIN 才显示“正在听”，单击不闪屏
}

void FridgeApp::FinishTalk(uint32_t held_ms) {
    if (!voice_.recording()) return;
    const size_t samples = voice_.StopRecording();
    board_.SetPowerLed(false);
    listen_patch_pending_ = false;
    // 按住多久按真正开始处理这次按下算：排队晚处理的按键，前面那段没录上
    const int64_t held = std::min<int64_t>(held_ms, NowMs() - talk_pressed_ms_);
    if (held < FRIDGE_PTT_MIN_MS || samples < static_cast<size_t>(FRIDGE_AUDIO_RATE) * 3 / 10) {
        GoToScreen(view_ == View::kVoice ? return_screen_ : 0);  // 单击圆键（或读回复时点一下打断）：回首页 / 回原来那页
        return;
    }
    ESP_LOGI(kTag, "recorded %u samples (%u ms)", static_cast<unsigned>(samples), static_cast<unsigned>(held_ms));
    released_ms_ = NowMs();
    ProcessVoice();
}

void FridgeApp::ProcessVoice() {
    busy_ = true;
    if (!EnsureOnline(8000)) {
        ShowBarMessage(net_.wifi_failed() ? "No Wi-Fi - hold UP 3s to set up" : "Connecting to Wi-Fi...");
        busy_ = false;
        return;
    }
    // 刚醒来还没确认过服务器：只拉一次配置（确认地址、校时），完整同步放到回复之后，别让人多等。
    // 已经知道电脑不在线、或者这次试了连不上：有离线包就直接找 DeepSeek
    const bool was_synced = server_ok_;
    if (!server_ok_) {
        if (offline::Ready() && OfflineKnown()) {
            ProcessVoiceOffline();
            return;
        }
        if (!FetchConfig(true, offline::Ready() ? 3000 : 0, !offline::Ready())) {
            if (offline::Ready() && !token_rejected_ && OfflineKnown()) {
                ProcessVoiceOffline();
                return;
            }
            ShowBarMessage("Server unreachable - try again");
            busy_ = false;
            return;
        }
    }
    if (display_.HasBase() && patch_think_ != nullptr) {
        ShowPatchAsync(patch_think_);  // 不等它刷完，马上上传
        g_rtc.frame_hash[0] = 0;
    }
    size_t wav_len = 0;
    uint8_t* wav = voice_.BuildWav(&wav_len);
    HttpResult r;
    char rate[8];
    std::snprintf(rate, sizeof(rate), "%d", FRIDGE_AUDIO_RATE);
    // 顺带上报设备这边的耗时（后端记进日志）：beep = 开机到开始录音（只在醒来后第一句），wait = 松开到开始上传
    char path[80];
    std::snprintf(path, sizeof(path), "/api/device/voice?beep=%lld&wait=%lld",
                  first_talk_ ? static_cast<long long>(talk_started_ms_) : -1LL,
                  static_cast<long long>(NowMs() - released_ms_));
    first_talk_ = false;
    const bool ok = wav != nullptr && net_.Post(path, wav, wav_len, "audio/wav", "X-Audio-Rate", rate, &r, 60000);
    heap_caps_free(wav);
    JoinPatch();  // 后面要动屏幕了，先等状态条刷完
    if (!ok || r.status != 200) {
        server_ok_ = false;
        if (r.connect_failed && net_.Connected() && offline::Ready()) {  // 录音没发出去：电脑刚刚关了
            MarkOffline();
            ProcessVoiceOffline();
            return;
        }
        ShowBarMessage(r.status == 401 ? "Device token rejected" : "Server error - try again");
        busy_ = false;
        return;
    }
    SyncTime(r);
    std::string audio_url;
    return_screen_ = 0;
    cJSON* root = cJSON_Parse(reinterpret_cast<const char*>(r.body));
    if (root != nullptr) {
        const cJSON* audio = cJSON_GetObjectItem(root, "audio");
        const cJSON* url = cJSON_IsObject(audio) ? cJSON_GetObjectItem(audio, "url") : nullptr;
        if (cJSON_IsString(url)) audio_url = url->valuestring;
        const cJSON* scr = cJSON_GetObjectItem(root, "screen");
        if (cJSON_IsNumber(scr)) return_screen_ = scr->valueint;
        const cJSON* task = cJSON_GetObjectItem(root, "task");
        const cJSON* tid = cJSON_IsObject(task) ? cJSON_GetObjectItem(task, "id") : nullptr;
        if (cJSON_IsString(tid)) {
            const cJSON* poll = cJSON_GetObjectItem(task, "poll_ms");
            const cJSON* wait = cJSON_GetObjectItem(task, "wait_s");
            WatchTask(tid->valuestring, cJSON_IsNumber(poll) ? poll->valueint : 2000,
                      cJSON_IsNumber(wait) ? wait->valueint : 90);
        }
        cJSON_Delete(root);
    }
    // 先刷屏显示回复：后端这时在后台合成语音，刷完屏再去取（还没合成完后端会等着）
    view_ = View::kVoice;
    FetchAndShow();
    PlayFrom(audio_url);
    if (was_synced) {
        FetchAlarms();  // 可能刚加了提醒或计时
    } else {
        Sync(true);     // 醒来后第一句话：补上完整同步（提醒列表、状态条、离线时按的确认）
    }
    busy_ = false;
}

// 电脑不在线：识别 → AI（拿离线包里的提示词和数据快照）→ 显示 → 朗读，全找 DeepSeek。
// 这句话和 AI 的结构化结果存进 flash，电脑回来后补交（offline.cc）；提醒、计时先在设备上记着，到点照样响
void FridgeApp::ProcessVoiceOffline() {
    busy_ = true;
    const offline::Kit& kit = offline::Get();
    if (display_.HasBase() && patch_think_ != nullptr) {
        ShowPatchAsync(patch_think_);
        g_rtc.frame_hash[0] = 0;
    }
    const int64_t t0 = NowMs();
    size_t wav_len = 0;
    uint8_t* wav = voice_.BuildWav(&wav_len);
    auto* cloud = new (std::nothrow) Cloud(kit.host, kit.key);
    std::string text, reply;
    bool heard = false;  // 连上了 DeepSeek（回复可以朗读）
    return_screen_ = 0;
    if (cloud == nullptr || wav == nullptr) {
        reply = "设备内存不够，请再试一次。";
    } else if (!cloud->Asr(kit.asr, wav, wav_len, &text)) {
        reply = cloud->error();
    } else if (text.empty()) {
        reply = "没听清，请靠近一点再说一次。";
        heard = true;
    } else {
        heard = true;
        const int64_t t = time_.Now();
        const std::string body = offline::BuildRequest(NowText(), offline::History(t), text);
        HttpResult r;
        cJSON* result = nullptr;
        if (!cloud->Messages(kit.chat, body, &r, 45000)) {
            reply = cloud->error();
        } else if ((result = offline::ParseRespond(r)) == nullptr) {
            reply = "AI 返回的结果格式不对，请再说一次。";
        } else {
            reply = JStr(result, "reply");
            const std::string id = offline::AddItem(t, text, reply, result);
            return_screen_ = ApplyOfflineResult(result, id.empty() ? std::to_string(t) : id);
            cJSON_Delete(result);
        }
    }
    heap_caps_free(wav);
    ESP_LOGI(kTag, "offline voice %lld ms: \"%s\" -> \"%s\"", static_cast<long long>(NowMs() - t0), text.c_str(),
             reply.c_str());
    JoinPatch();
    view_ = View::kVoice;
    ShowOfflineReply(text, reply);
    if (heard && !reply.empty()) {
        SpeakOffline(cloud, reply);  // 交给后台任务合成、播放，连接接着用
    } else {
        delete cloud;
    }
    busy_ = false;
}

void FridgeApp::ShowOfflineReply(const std::string& said, const std::string& reply) {
    ZectrixCanvas& c = SharedCanvas();
    c.Clear(true);
    if (!cjk::Ready()) {  // 还没从电脑取到字库：只能写英文，回复照样朗读
        ShowFullMessage("PC OFFLINE", "Answered directly by DeepSeek", "(Chinese font not downloaded yet)");
        return;
    }
    c.FillRect(0, 0, 400, 34, true);
    cjk::Draw(c, 10, (34 - cjk::Height(cjk::kLarge)) / 2, "语音助手", cjk::kLarge, true);
    const std::string right = "电脑离线  " + time_.ClockText(g_rtc.clock_24h, time_.Now());
    cjk::Draw(c, 390 - cjk::Width(right, cjk::kSmall), (34 - cjk::Height(cjk::kSmall)) / 2, right, cjk::kSmall, true);
    int y = 42;
    if (!said.empty()) {
        for (const std::string& line : cjk::Wrap("你说：" + said, cjk::kSmall, 376, 2)) {
            cjk::Draw(c, 12, y, line, cjk::kSmall);
            y += cjk::LineHeight(cjk::kSmall);
        }
        y += 4;
        c.Line(12, y, 388, y);
        y += 8;
    }
    const int lh = cjk::LineHeight(cjk::kLarge);
    for (const std::string& line : cjk::Wrap(reply.empty() ? "（没有回复）" : reply, cjk::kLarge, 376,
                                             std::max(1, (kFooterY - 4 - y) / lh))) {
        cjk::Draw(c, 12, y, line, cjk::kLarge);
        y += lh;
    }
    c.Line(0, kFooterY, 399, kFooterY);
    const std::string hint = "按任意键返回    按住圆键继续说";
    cjk::Draw(c, (400 - cjk::Width(hint, cjk::kSmall)) / 2, kFooterY + 6, hint, cjk::kSmall);
    if (display_.Show(c.data(), !base_real_) == ESP_OK) base_real_ = true;
    g_rtc.frame_hash[0] = 0;
    g_rtc.clock_on_screen = 0;
    showing_cached_ = false;
    sticky_ = false;
    anim_n_ = 0;
}

// AI 的结果里设备自己能先办的：提醒和计时记进本地提醒表（到点照样响）；完成 / 删除了的提醒不再响。
// 其余（待办、备忘、冰箱、天气地点、联网查询）等电脑回来补交时由后端执行。返回回复后该显示第几屏
int FridgeApp::ApplyOfflineResult(const cJSON* result, const std::string& item_id) {
    const int64_t now = time_.Now();
    char id[sizeof(AlarmSlot::id)];
    int k = 0;
    const cJSON* op = nullptr;
    cJSON_ArrayForEach(op, cJSON_GetObjectItem(result, "todos")) {
        const int idx = k++;
        const char* action = JStr(op, "action");
        const char* title = JStr(op, "title");
        if (action == nullptr) continue;
        if (std::strcmp(action, "add") != 0) {
            const cJSON* tid = cJSON_GetObjectItem(op, "todo_id");
            char prefix[24] = {};
            if (cJSON_IsNumber(tid)) std::snprintf(prefix, sizeof(prefix), "todo-%d-", tid->valueint);
            for (int i = 0; i < g_rtc.alarm_count; ++i) {
                AlarmSlot& s = g_rtc.alarms[i];
                const bool same = prefix[0] ? std::strncmp(s.id, prefix, std::strlen(prefix)) == 0
                                            : (title && std::strncmp(s.id, "off-", 4) == 0 && std::strcmp(s.title, title) == 0);
                if (same && !s.is_timer) s.done = 1;
            }
            if (std::strcmp(action, "update") != 0) continue;
        }
        if (!cJSON_IsTrue(cJSON_GetObjectItem(op, "remind"))) continue;
        const int64_t at = LocalEpoch(JStr(op, "due_date"), JStr(op, "due_time"), now);
        if (at <= now) continue;
        std::snprintf(id, sizeof(id), "off-%s-%d", item_id.c_str(), idx);
        AddLocalAlarm(id, at, false, title ? title : "提醒");
    }
    const cJSON* timer = cJSON_GetObjectItem(result, "timer");
    const char* ta = cJSON_IsObject(timer) ? JStr(timer, "action") : nullptr;
    if (ta != nullptr) {
        for (int i = 0; i < g_rtc.alarm_count; ++i) {  // 同一时间只有一个计时：新开的替换旧的，取消就都不响
            if (g_rtc.alarms[i].is_timer) g_rtc.alarms[i].done = 1;
        }
        const char* label = JStr(timer, "label");
        if (std::strcmp(ta, "start_countdown") == 0) {
            const int secs = std::min(JInt(timer, "seconds", 0), 12 * 3600);
            if (secs > 0) {
                std::snprintf(id, sizeof(id), "off-%s-t0", item_id.c_str());
                AddLocalAlarm(id, now + secs, true,
                              (label ? std::string(label) + "的" : std::string()) + Duration(secs) + "倒计时到了");
            }
        } else if (std::strcmp(ta, "start_pomodoro") == 0) {
            const int work = std::clamp(JInt(timer, "work_minutes", 25), 1, 180);
            const int brk = std::clamp(JInt(timer, "break_minutes", 5), 1, 60);
            const int rounds = std::clamp(JInt(timer, "rounds", 4), 1, 12);
            const bool last_break = offline::Get().last_break;
            int64_t t = now;
            int phase = 0;
            for (int i = 1; i <= rounds; ++i) {
                const bool last = i == rounds;
                t += work * 60;
                std::snprintf(id, sizeof(id), "off-%s-t%d", item_id.c_str(), phase++);
                AddLocalAlarm(id, t, true, "第" + std::to_string(i) + "轮专注结束" +
                              (last && !last_break ? std::string("，番茄钟完成") : "，休息" + std::to_string(brk) + "分钟"));
                if (!last || last_break) {
                    t += brk * 60;
                    std::snprintf(id, sizeof(id), "off-%s-t%d", item_id.c_str(), phase++);
                    AddLocalAlarm(id, t, true, last ? std::string("休息结束，番茄钟完成")
                                                    : "休息结束，开始第" + std::to_string(i + 1) + "轮专注");
                }
            }
        }
    }
    const int screen = offline::ScreenOf(JStr(result, "show"));
    return screen >= 0 ? screen : 0;
}

void FridgeApp::AddLocalAlarm(const std::string& id, int64_t at, bool is_timer, const std::string& title) {
    AlarmSlot slot = {};
    std::snprintf(slot.id, sizeof(slot.id), "%s", id.c_str());
    slot.at = at;
    slot.is_timer = is_timer;
    std::snprintf(slot.title, sizeof(slot.title), "%s", cjk::TruncateUtf8(title, sizeof(slot.title) - 1).c_str());
    if (g_rtc.alarm_count < kMaxAlarms) {
        g_rtc.alarms[g_rtc.alarm_count++] = slot;
    } else {  // 满了：挤掉最晚的那个（这个比它还晚就不加了）
        int latest = 0;
        for (int i = 1; i < g_rtc.alarm_count; ++i) {
            if (g_rtc.alarms[i].at > g_rtc.alarms[latest].at) latest = i;
        }
        if (g_rtc.alarms[latest].at <= at) return;
        g_rtc.alarms[latest] = slot;
    }
    ESP_LOGI(kTag, "local alarm %s in %lld s", slot.id, static_cast<long long>(at - time_.Now()));
}

namespace {
struct SpeakJob {
    FridgeApp* app;
    Cloud* cloud;
    std::string text;
    std::string path;
    std::string voice;
    uint32_t gen;
};
}  // namespace

void FridgeApp::SpeakOffline(Cloud* cloud, const std::string& text) {
    const offline::Kit& kit = offline::Get();
    auto* job = keys_.OkHeld() ? nullptr  // 已经按着圆键要说下一句了，这段不用读
                               : new (std::nothrow) SpeakJob{this, cloud, text, kit.tts, kit.voice, voice_.generation()};
    if (job == nullptr) {
        delete cloud;
        return;
    }
    ++audio_fetching_;
    // TLS 连接可能要重新握手，栈给大一点
    if (xTaskCreate(SpeakTaskEntry, "speak", 12288, job, 5, nullptr) != pdPASS) {
        --audio_fetching_;
        delete cloud;
        delete job;
        ESP_LOGW(kTag, "speak task not started");
    }
}

void FridgeApp::SpeakTaskEntry(void* arg) {
    auto* job = static_cast<SpeakJob*>(arg);
    FridgeApp* self = job->app;
    int16_t* pcm = nullptr;
    size_t samples = 0;
    if (self->voice_.generation() == job->gen && job->cloud->Tts(job->path, job->text, job->voice, &pcm, &samples)) {
        self->voice_.PlayAsync(pcm, samples, job->gen);  // 合成的时候有人插话就不放
    }
    delete job->cloud;
    delete job;
    --self->audio_fetching_;
    vTaskDelete(nullptr);
}

// 回复语音（16 kHz s16le 裸 PCM）在后台任务里取、取到就放。后端还在合成时会等着（最多 25 秒），
// 放在主循环里取的话这段时间按键没人管；现在取的过程中、播放中按圆键都能马上插话（StartTalk → StopPlayback）。
namespace {
struct AudioJob {
    FridgeApp* app;
    std::string url;
    uint32_t gen;
};
}  // namespace

void FridgeApp::PlayFrom(const std::string& url) {
    if (url.empty() || keys_.OkHeld()) return;  // 已经按着圆键要说下一句了，这段不用放
    auto* job = new (std::nothrow) AudioJob{this, url, voice_.generation()};
    if (job == nullptr) return;
    ++audio_fetching_;
    if (xTaskCreate(AudioTaskEntry, "audio", 8192, job, 5, nullptr) != pdPASS) {
        --audio_fetching_;
        delete job;
        ESP_LOGW(kTag, "audio task not started");
    }
}

void FridgeApp::AudioTaskEntry(void* arg) {
    auto* job = static_cast<AudioJob*>(arg);
    FridgeApp* self = job->app;
    self->FetchAndPlay(job->url, job->gen);  // 局部变量在函数里析构完，再删任务
    delete job;
    --self->audio_fetching_;
    vTaskDelete(nullptr);
}

void FridgeApp::FetchAndPlay(const std::string& url, uint32_t gen) {
    if (voice_.generation() != gen) return;
    HttpResult a;
    if (net_.Get(url, &a, 30000) && a.status == 200 && a.len >= 2) {
        const size_t samples = a.len / 2;
        voice_.PlayAsync(reinterpret_cast<int16_t*>(a.Release()), samples, gen);  // 取的时候有人插话就不放
    }
}

void FridgeApp::WatchTask(const char* id, int poll_ms, int wait_s) {
    task_id_ = id;
    task_poll_ms_ = std::max(500, poll_ms > 0 ? poll_ms : 2000);
    task_next_poll_ms_ = NowMs() + std::max(0, poll_ms);
    task_deadline_ms_ = NowMs() + static_cast<int64_t>(std::max(5, wait_s)) * 1000;
    ESP_LOGI(kTag, "waiting for research task %s (%d s)", id, wait_s);
}

// 问后端联网查询好了没有；好了就显示结果页并朗读。等太久就不等了（结果留在后端，下次醒来同步时补送）
void FridgeApp::PollTask() {
    const int64_t now = NowMs();
    if (now > task_deadline_ms_) {
        ESP_LOGI(kTag, "research task %s: gave up waiting", task_id_.c_str());
        task_id_.clear();
        return;
    }
    task_next_poll_ms_ = now + task_poll_ms_;
    if (!net_.Connected()) return;
    HttpResult r;
    if (!net_.Get("/api/device/task/" + task_id_, &r, 5000) || r.status != 200) {
        if (r.status == 404) task_id_.clear();
        return;
    }
    std::string status, audio_url;
    int screen = 0;
    cJSON* root = cJSON_Parse(reinterpret_cast<const char*>(r.body));
    if (root != nullptr) {
        const cJSON* st = cJSON_GetObjectItem(root, "status");
        if (cJSON_IsString(st)) status = st->valuestring;
        const cJSON* audio = cJSON_GetObjectItem(root, "audio");
        const cJSON* url = cJSON_IsObject(audio) ? cJSON_GetObjectItem(audio, "url") : nullptr;
        if (cJSON_IsString(url)) audio_url = url->valuestring;
        const cJSON* scr = cJSON_GetObjectItem(root, "screen");
        if (cJSON_IsNumber(scr)) screen = scr->valueint;
        cJSON_Delete(root);
    }
    if (status.empty() || status == "running") return;
    ESP_LOGI(kTag, "research task %s: %s", task_id_.c_str(), status.c_str());
    idle_target_ = task_id_.rfind("cc-", 0) == 0 ? screen : 0;  // Claude 提醒看完后停在 Claude 页
    task_id_.clear();
    busy_ = true;
    return_screen_ = screen;
    view_ = View::kVoice;  // 后端已经把语音结果页换成了查询结果
    FetchAndShow();
    PlayFrom(audio_url);
    busy_ = false;
    last_activity_ms_ = NowMs();  // 留时间看结果再睡
}

void FridgeApp::PatchTaskEntry(void* arg) {
    auto* self = static_cast<FridgeApp*>(arg);
    self->display_.ShowPatch(self->patch_bits_, self->patch_rect_[0], self->patch_rect_[1], self->patch_rect_[2],
                             self->patch_rect_[3]);
    xSemaphoreGive(self->patch_done_);
    vTaskDelete(nullptr);
}

// 在后台任务里局刷状态条；刷的期间主程序不能碰屏幕，要先 JoinPatch()
void FridgeApp::ShowPatchAsync(const uint8_t* bits) {
    if (patch_done_ == nullptr) patch_done_ = xSemaphoreCreateBinary();
    patch_bits_ = bits;
    if (patch_done_ != nullptr &&
        xTaskCreatePinnedToCore(PatchTaskEntry, "patch", 6144, this, 5, nullptr, 1) == pdPASS) {
        patch_running_ = true;
        return;
    }
    display_.ShowPatch(bits, patch_rect_[0], patch_rect_[1], patch_rect_[2], patch_rect_[3]);  // 建不了任务就照旧
}

void FridgeApp::JoinPatch() {
    if (!patch_running_) return;
    if (xSemaphoreTake(patch_done_, pdMS_TO_TICKS(30000)) != pdTRUE) {
        ESP_LOGE(kTag, "status patch refresh did not finish");  // 驱动自己有 BUSY 超时，正常到不了这里
    }
    patch_running_ = false;
}

// ================================================================ 按键

void FridgeApp::HandleKey(const KeyMsg& m) {
    switch (m.event) {
        case KeyEvent::kOkDown:
            // 只认现在还按着的。忙的时候（刷屏、上传、等回复）按的键会排队，等处理到时早就松开了；
            // 以前会把它当成新的一句话，录到一段空白，于是一遍遍地回“没有听到声音”
            if (!keys_.OkHeld()) break;
            idle_target_ = 0;
            StartTalk();
            break;
        case KeyEvent::kOkUp:
            if (keys_.OkHeld()) break;  // 排队的旧“松开”，现在又按着了：等这一次真正松开再结束
            FinishTalk(m.held_ms);
            break;
        case KeyEvent::kUp:
        case KeyEvent::kDown: {
            if (busy_ || voice_.recording()) break;
            idle_target_ = 0;
            if (view_ == View::kVoice) {
                GoToScreen(return_screen_);
                break;
            }
            const int n = std::max(1, g_rtc.screens);
            GoToScreen((g_rtc.screen + (m.event == KeyEvent::kDown ? 1 : n - 1)) % n);
            break;
        }
        case KeyEvent::kDownLong:
            Shutdown();
        case KeyEvent::kUpLong:
            if (busy_ || voice_.recording()) break;  // 响铃时按键由 Ring() 自己处理，到不了这里
            Provision();
    }
}

// ================================================================ 主循环

void FridgeApp::Interactive() {
    interactive_ = true;
    board_.InitPeripherals();
    if (!time_.Valid()) time_.LoadFromRtc(board_.rtc());
    if (!voice_.Init(&board_)) ESP_LOGE(kTag, "voice disabled");
    LoadPatches(false);  // “正在听 / 思考中”状态条先用存着的（电脑不在线时也有）
    net_.StartConnect(&g_rtc.wifi);
    pair::StartUsbListener(&net_);  // 插着电脑时随时可以重新配对（换电脑、加 Wi-Fi）
    if (!net_.HasCredentials()) Provision();  // 配置里和 NVS 里都没有 Wi-Fi：直接进配网
    last_activity_ms_ = NowMs();
    bool wifi_error_shown = false;

    while (true) {
        if (pair::RestartRequested() && !voice_.recording()) RestartAfterPairing();
        if (!online_ && net_.Connected() && !voice_.recording() && !busy_) {
            EnsureOnline(0);
            Sync(true);
        }
        if (!online_ && net_.wifi_failed() && !wifi_error_shown && !display_.HasBase()) {
            wifi_error_shown = true;
            const std::string tried = net_.cred_count() > 1 ? "None of the saved networks answered"
                                                            : "Could not join " + net_.ssid();
            ShowFullMessage("WI-FI NOT CONNECTED", tried.c_str(), "Hold UP 3s for Wi-Fi setup");
        }

        KeyMsg m;
        const TickType_t wait = voice_.recording() ? pdMS_TO_TICKS(30) : pdMS_TO_TICKS(200);
        if (keys_.Wait(&m, wait)) {
            last_activity_ms_ = NowMs();
            HandleKey(m);
            last_activity_ms_ = NowMs();
            continue;
        }

        const int64_t now = NowMs();
        if (listen_patch_pending_ && voice_.recording() && now - talk_started_ms_ >= FRIDGE_PTT_MIN_MS) {
            listen_patch_pending_ = false;
            if (display_.HasBase() && patch_listen_ != nullptr) {
                display_.ShowPatch(patch_listen_, patch_rect_[0], patch_rect_[1], patch_rect_[2], patch_rect_[3]);
                g_rtc.frame_hash[0] = 0;
            }
        }
        if (voice_.recording() && now - talk_started_ms_ > FRIDGE_MAX_RECORD_S * 1000) {
            FinishTalk(static_cast<uint32_t>(now - talk_started_ms_));  // 录满了，直接发
            continue;
        }
        if (now - last_status_ms_ > 5000) UpdateStatus();
        if (ota_verify_ && now > kOtaVerifyMs && !voice_.recording()) ota::RollBack();
        if (busy_ || voice_.recording()) continue;

        CheckAlarms();
        if (!Speaking()) ClockTick();
        if (!Speaking()) AnimTick(now);
        if (!task_id_.empty() && !Speaking() && now >= task_next_poll_ms_) {
            PollTask();
            continue;
        }

        if (online_ && !server_ok_ && net_.Connected() &&
            now - last_retry_ms_ > (OfflineKnown() ? kOfflineRetryMs : 20000)) {
            last_retry_ms_ = now;
            Sync(true);  // Wi-Fi 通了但后端没连上（电脑没开 / 防火墙）：定时重试
        }
        if (online_ && server_ok_ && time_.Valid() &&
            (time_.Now() >= g_rtc.last_sync + g_rtc.poll_s || LocalDay(time_.Now()) != LocalDay(g_rtc.last_sync))) {
            Sync(true);  // 醒着的时候也定时同步（提醒列表、首页内容、跨零点）
        }

        if (Speaking()) continue;
        const int64_t idle = now - last_activity_ms_;
        if (!task_id_.empty()) continue;  // 在等联网查询的结果：不回首页、不睡
        const bool stay = sticky_ && view_ == View::kScreen;  // 停在 Claude 页这种页面：不回首页
        const bool away = g_rtc.screen != idle_target_ || view_ != View::kScreen;
        if (idle > FRIDGE_IDLE_HOME_MS && !stay && away && net_.Connected()) {
            GoToScreen(idle_target_);
        }
        if (!usb_ && idle > FRIDGE_IDLE_SLEEP_MS && !ota_verify_) {  // 新固件还没确认：醒着等后端（最多 kOtaVerifyMs）
            if (!stay && away) GoToScreen(idle_target_);
            AnimRestore();
            Sleep();
        }
    }
}

// ================================================================ 配网

void FridgeApp::ShowSetupScreen(const std::string& ap, const std::string& pass, const std::string& status, bool full) {
    ZectrixCanvas& c = SharedCanvas();
    c.Clear(true);
    c.FillRect(0, 0, 400, 40, true);
    c.Text(12, 12, "NOTE4 ASSISTANT", 1, true);
    c.TextCentered(50, "WI-FI SETUP", 2);
    c.Text(24, 104, "Hotspot", 1);
    c.Text(112, 96, ap.c_str(), 2);
    c.Text(24, 144, "Password", 1);
    c.Text(112, 136, pass.c_str(), 2);
    c.TextCentered(182, "Use the mini program (Device > Wi-Fi setup)", 1);
    c.TextCentered(202, "or open http://192.168.4.1 in a browser", 1);
    c.FillRect(0, 228, 400, 30, true);
    c.TextCentered(235, status.c_str(), 1, true);
    c.TextCentered(270, "Hold UP 3s to cancel", 1);
    if (display_.Show(c.data(), full) == ESP_OK) base_real_ = true;
    g_rtc.frame_hash[0] = 0;
    g_rtc.clock_on_screen = 0;
}

// 配网模式：开热点 NOTE4-XXXXXX，手机（小程序或浏览器）连上来选 Wi-Fi、填密码；设备试连，连上就存进 NVS 重启。
// ▲ 再按住 3 秒取消；10 分钟（从进入或最近一次提交算）没配好就退出。这期间不睡、不响铃、不同步
void FridgeApp::Provision() {
    ESP_LOGW(kTag, "Wi-Fi setup mode");
    busy_ = true;
    voice_.StopPlayback();
    if (voice_.recording()) voice_.StopRecording();
    board_.SetPowerLed(false);
    task_id_.clear();
    net_.StartConnect(&g_rtc.wifi);
    const std::string ap = provision::ApSsid();
    const std::string pass = provision::ApPassword();
    ShowSetupScreen(ap, pass, "Starting hotspot...", true);
    if (!provision::Start(&net_)) {
        ShowFullMessage("WI-FI SETUP FAILED", "Could not start the hotspot", "Restarting...");
        vTaskDelay(pdMS_TO_TICKS(3000));
        Restart();
    }
    ShowSetupScreen(ap, pass, "Waiting for your phone", false);
    provision::State shown = provision::State::kIdle;
    std::string shown_ssid;
    const int64_t entered = NowMs();
    while (true) {
        KeyMsg m;
        if (keys_.Wait(&m, pdMS_TO_TICKS(200)) && m.event == KeyEvent::kUpLong) {
            ESP_LOGI(kTag, "Wi-Fi setup cancelled");
            break;
        }
        if (pair::RestartRequested()) RestartAfterPairing();
        const provision::State st = provision::Poll();
        const std::string ssid = provision::Ssid().substr(0, 24);
        if (st != shown || ssid != shown_ssid) {
            shown = st;
            shown_ssid = ssid;
            if (st == provision::State::kConnected) {
                const std::string line = "Connected to " + ssid;
                ShowFullMessage("WI-FI SAVED", line.c_str(), "Restarting...");
                // 刚无线更新、还没被后端确认的新固件：配网都成功了说明它能用，先确认，
                // 否则下面的重启会被引导程序当成“新固件起不来”退回旧版本（旧版本可能不认这个新网络）
                if (ota_verify_) {
                    ota::MarkValid();
                    ota_verify_ = false;
                }
                // 热点再开一会儿，让手机读到结果（STA 换信道时手机可能已经掉线，小程序会改看后端）
                const int64_t until = NowMs() + 15000;
                while (NowMs() < until) {
                    provision::Poll();
                    vTaskDelay(pdMS_TO_TICKS(200));
                }
                Restart();
            }
            std::string line = "Waiting for your phone";
            if (st == provision::State::kConnecting) {
                line = "Connecting to " + ssid + "...";
            } else if (st == provision::State::kFailed) {
                const std::string r = provision::Reason();
                line = r == "wrong_password" ? "Wrong password - try again"
                     : r == "not_found"      ? "Network not found (2.4 GHz only)"
                     : r == "timeout"        ? "Timed out - try again"
                                             : "Could not connect - try again";
            }
            ShowSetupScreen(ap, pass, line, false);
        }
        const int64_t deadline = std::max(entered, provision::LastSubmitMs()) + kSetupTimeoutMs;
        if (st != provision::State::kConnecting && NowMs() > deadline) {
            ESP_LOGW(kTag, "Wi-Fi setup timed out");
            break;
        }
    }
    if (net_.HasCredentials()) {
        ShowFullMessage("WI-FI SETUP CLOSED", "Nothing changed", "Restarting...");
        Restart();
    }
    // 一个账号都没有：深睡（按键唤醒后又会进配网），别一直开着热点耗电
    ShowFullMessage("NO WI-FI", "Press OK, then hold UP 3s", "to set up Wi-Fi");
    Sleep();
}

// ================================================================ 和电脑配对

void FridgeApp::ShowPairScreen(bool full) {
    ZectrixCanvas& c = SharedCanvas();
    c.Clear(true);
    c.FillRect(0, 0, 400, 40, true);
    c.Text(12, 12, "NOTE4 MOBILE", 1, true);
    c.TextCentered(54, "PAIR WITH A COMPUTER", 2);
    c.Text(20, 98, "1. Install NOTE4 Mobile on the laptop", 1);
    c.Text(20, 116, "   (Windows or Ubuntu: pair once).", 1);
    c.Text(20, 142, "2. Connect this device to it by USB.", 1);
    c.Text(20, 168, "3. Open http://127.0.0.1:8781 there", 1);
    c.Text(20, 186, "   and click \"Pair device\".", 1);
    const std::string id = "Device: " + net_.device_id();
    c.Text(20, 214, id.c_str(), 1);
    c.FillRect(0, 240, 400, 30, true);
    c.TextCentered(247, usb_ ? "USB connected - waiting for the computer" : "On battery - plug in USB to pair", 1, true);
    c.TextCentered(280, "Hold DOWN 3s to power off", 1);
    if (display_.Show(c.data(), full) == ESP_OK) base_real_ = true;
    g_rtc.frame_hash[0] = 0;
    g_rtc.clock_on_screen = 0;
}

void FridgeApp::Unpaired() {
    ESP_LOGW(kTag, "not paired with a computer yet");
    interactive_ = true;
    board_.InitPeripherals();
    pair::StartUsbListener(&net_);
    ShowPairScreen(true);
    bool shown_usb = usb_;
    int64_t last_activity = NowMs();
    while (true) {
        if (pair::RestartRequested()) RestartAfterPairing();
        KeyMsg m;
        if (keys_.Wait(&m, pdMS_TO_TICKS(200))) {
            last_activity = NowMs();
            if (m.event == KeyEvent::kDownLong) Shutdown();
        }
        if (NowMs() - last_status_ms_ > 3000) UpdateStatus();
        if (usb_ != shown_usb) {
            shown_usb = usb_;
            last_activity = NowMs();
            ShowPairScreen(false);
        }
        if (!usb_ && NowMs() - last_activity > FRIDGE_IDLE_SLEEP_MS) SleepUntilKey();
    }
}

void FridgeApp::RestartAfterPairing() {
    voice_.StopPlayback();
    const std::string& msg = pair::RestartMessage();
    ShowFullMessage(msg.substr(0, 25).c_str(), "Restarting...", nullptr);
    // 换了电脑：上次的服务器地址、AP 提示、画面和提醒都不算数了
    g_rtc.server_ip = 0;
    g_rtc.wifi.channel = 0;
    g_rtc.frame_hash[0] = 0;
    g_rtc.alarm_count = 0;
    g_rtc.ack_count = 0;
    g_rtc.last_sync = 0;
    if (ota_verify_) {  // 能收到配对说明这个固件能用，别让重启被当成“新固件起不来”
        ota::MarkValid();
        ota_verify_ = false;
    }
    vTaskDelay(pdMS_TO_TICKS(500));
    Restart();
}

// 没配对、用电池、没人动：只留按键唤醒（不定时醒，醒了也没处可连）
void FridgeApp::SleepUntilKey() {
    ESP_LOGI(kTag, "deep sleep until a key is pressed");
    PrepareForSleep();
    esp_sleep_enable_ext1_wakeup_io((1ULL << ZECTRIX_BUTTON_OK) | (1ULL << ZECTRIX_BUTTON_DOWN),
                                    ESP_EXT1_WAKEUP_ANY_LOW);
    esp_deep_sleep_start();
}

void FridgeApp::Restart() {
    display_.PowerOff();
    net_.Stop();
    esp_restart();  // 电池锁存脚是 hold 住的，软件重启不断电
}

// ================================================================ 睡眠 / 关机

void FridgeApp::PrepareForSleep() {
    voice_.Shutdown();
    display_.PowerOff();
    net_.Stop();
    while (Keys::AnyPressed()) vTaskDelay(pdMS_TO_TICKS(20));  // 按着键去睡会立刻被唤醒
    board_.SetPowerLed(false);
    if (board_.nfc() != nullptr) board_.nfc()->PowerOff();
    board_.SetAudioPower(false);  // AVDD_3V3（含 I2C 上拉）
    gpio_set_level(ZECTRIX_NFC_POWER, 0);
    gpio_hold_en(ZECTRIX_NFC_POWER);
    gpio_set_level(ZECTRIX_AUDIO_PA, 0);
    gpio_hold_en(ZECTRIX_AUDIO_PA);
    gpio_deep_sleep_hold_en();  // GPIO42/46 是数字 IO，深睡保持电平要这一步
}

void FridgeApp::Sleep() {
    // 无线更新后的新固件一直没连上后端：退回旧版本。深睡醒来时引导程序不检查这个（为了醒得快），只能在这里做
    if (ota_verify_) ota::RollBack();
    const int64_t now = time_.Now();
    const int64_t wake = NextWake();
    ESP_LOGI(kTag, "deep sleep %lld s", static_cast<long long>(wake - now));
    PrepareForSleep();
    // GPIO17（电池锁存）在 board 初始化时已 hold 为高，深睡期间保持供电
    esp_sleep_enable_ext1_wakeup_io((1ULL << ZECTRIX_BUTTON_OK) | (1ULL << ZECTRIX_BUTTON_DOWN),
                                    ESP_EXT1_WAKEUP_ANY_LOW);
    esp_sleep_enable_timer_wakeup(static_cast<uint64_t>(wake - now) * 1000000ULL);
    esp_deep_sleep_start();
}

void FridgeApp::Shutdown() {
    ESP_LOGI(kTag, "power off");
    ZectrixCanvas& c = SharedCanvas();
    c.Clear(true);
    c.TextCentered(120, "POWERED OFF", 2);
    c.TextCentered(170, "Press DOWN to turn on", 1);
    display_.Show(c.data(), true);
    g_rtc.frame_hash[0] = 0;
    g_rtc.clock_on_screen = 0;
    PrepareForSleep();  // 等下键松开
    board_.CutBatteryPower();
    vTaskDelay(pdMS_TO_TICKS(300));
    // 还活着说明插着 USB：只留按键唤醒
    esp_sleep_enable_ext1_wakeup_io((1ULL << ZECTRIX_BUTTON_OK) | (1ULL << ZECTRIX_BUTTON_DOWN),
                                    ESP_EXT1_WAKEUP_ANY_LOW);
    esp_deep_sleep_start();
}
