#pragma once

#include <atomic>

#include <cstdint>
#include <string>

#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

#include "display.h"
#include "keys.h"
#include "net.h"
#include "ota.h"
#include "timekeeper.h"
#include "voice.h"
#include "zectrix_board.h"

class Cloud;
class ZectrixCanvas;
struct cJSON;

// 墨水屏助手固件主逻辑。画面全部由后端渲染，这里负责：
//  - ▲▼ 翻屏（后端决定有几屏）、按住圆键录音 → 上传 → 播放回复
//  - 首页时钟本地每分钟走（只局刷时钟区域，深睡之间不联网）
//  - 提醒到点响铃（圆键完成 / ▼ 稍后 / ▲ 关闭），离线也能响
//  - 用电池时深睡，按“下一次走时 / 提醒 / 同步 / 零点”中最早的时刻醒来；插 USB 时常亮
//  - 电脑（后端）不在线时：直连 DeepSeek 听说（offline.cc / cloud.cc），翻页看缓存的页面，回复页、提醒页用自带字库画（cjk.cc），
//    离线时说的话存着，电脑回来后补交
class FridgeApp {
public:
    void Run();

private:
    enum class View { kScreen, kVoice };

    // 启动路径
    void ShortWake();
    [[noreturn]] void Interactive();

    // 联网和同步
    bool EnsureOnline(int timeout_ms);
    bool Rediscover();
    bool Sync(bool interactive);
    // timeout_ms ≤ 0：默认超时；rediscover：地址连不上时查一次 mDNS
    bool FetchConfig(bool interactive, int timeout_ms = 0, bool rediscover = true);
    void FetchGlyphs();
    bool FetchAlarms();
    void FlushAcks();
    void SyncTime(const HttpResult& r);
    void MaybeUpdate(bool interactive);
    void LoadPatches(bool fetch);  // fetch=false：只读存着的
    void UpdateNfc(const char* url);

    // 电脑不在线（offline.cc）
    bool OfflineKnown() const;     // 已经知道后端连不上（这次醒来还没连上过，而且上次试的时候连不上）
    void MarkOffline();
    void MarkOnline();
    bool FlushOutbox();            // 补交离线时说过的话；都交完了返回 true
    void UpdateOfflineKit();
    void UpdateFont();
    void SyncAlarmsQuick();        // 再响 / 响完之后：后端在就补交、刷新提醒列表
    void CacheFrame(const uint8_t* frame, bool has_clock, const std::string& hash);
    bool ShowCachedScreen();       // 显示缓存的这一屏，页脚写“电脑离线”
    void DrawOfflineFooter(ZectrixCanvas& c, int64_t saved_at);
    std::string NowText() const;

    // 画面
    bool FetchAndShow(bool force_full = false);
    void UpdateAnim(const HttpResult& r, bool shown_new);
    void AnimTick(int64_t now);
    void AnimRestore();
    void OverlayClock(uint8_t* frame, const std::string& text);
    void ClockTick();
    void GoToScreen(int screen);
    void ShowFullMessage(const char* title, const char* line1, const char* line2);
    void ShowBarMessage(const char* text);
    void ShowPatchAsync(const uint8_t* bits);
    void ShowSetupScreen(const std::string& ap, const std::string& pass, const std::string& status, bool full);
    void JoinPatch();
    static void PatchTaskEntry(void* arg);

    // 提醒
    bool AlarmDue() const;
    void CheckAlarms();
    void Ring(int idx);
    void QueueAck(const char* id, const char* action);
    int64_t NextWake() const;

    // 按键和语音
    void HandleKey(const KeyMsg& m);
    void StartTalk();
    void FinishTalk(uint32_t held_ms);
    void ProcessVoice();
    void ProcessVoiceOffline();
    void ShowOfflineReply(const std::string& said, const std::string& reply);
    int ApplyOfflineResult(const cJSON* result, const std::string& item_id);
    void AddLocalAlarm(const std::string& id, int64_t at, bool is_timer, const std::string& title);
    void SpeakOffline(Cloud* cloud, const std::string& text);
    static void SpeakTaskEntry(void* arg);
    bool ShowLocalAlarm(const std::string& title, int64_t at, bool is_timer, int rings);
    void WatchTask(const char* id, int poll_ms, int wait_s);
    void PollTask();
    void PlayFrom(const std::string& url);
    void FetchAndPlay(const std::string& url, uint32_t gen);
    static void AudioTaskEntry(void* arg);
    bool Speaking() const { return voice_.playing() || audio_fetching_.load() > 0; }  // 在读回复或者在取回复语音

    // 配网（provision.cc）：开热点等手机来填 Wi-Fi
    [[noreturn]] void Provision();
    [[noreturn]] void Restart();
    // 和电脑配对（pair.cc）：还没配对时停在提示页等 USB 配对；配好 / 解除后提示一下重启
    [[noreturn]] void Unpaired();
    void ShowPairScreen(bool full);
    [[noreturn]] void RestartAfterPairing();
    [[noreturn]] void SleepUntilKey();

    void UpdateStatus();
    void PrepareForSleep();
    [[noreturn]] void Sleep();
    [[noreturn]] void Shutdown();

    ZectrixBoard board_;
    Keys keys_;
    Display display_;
    Voice voice_;
    Net net_;
    TimeKeeper time_;
    Glyphs glyphs_;

    View view_ = View::kScreen;
    int return_screen_ = 0;       // 语音结果页按任意键回到哪一屏
    bool base_real_ = false;      // display_ 的基准图是不是屏幕上的真实整帧（走时假基准只保证时钟区域）
    bool online_ = false;
    bool server_ok_ = false;
    bool resolved_ = false;
    bool mdns_checked_ = false;   // 这次醒来查过 mDNS 了
    bool busy_ = false;
    bool usb_ = false;
    int battery_ = -1;
    bool interactive_ = false;
    bool token_rejected_ = false;  // 后端回 401：令牌不对（这台电脑不是配对的那台，或者后端重装过）
    // 离线包和字库：/config 里的版本（kit_known_ = 后端说了 "offline"，可能是 null = 关掉了离线模式）
    bool showing_cached_ = false;  // 屏上是缓存的页面（页脚写着“电脑离线”）
    bool kit_known_ = false;
    std::string kit_wanted_;
    std::string font_wanted_;
    // 无线更新：后端推送的新固件（/config 的 "ota"）；ota_verify_ = 这次是更新后第一次启动，连上后端才确认
    ota::Offer ota_offer_;
    bool ota_verify_ = false;
    bool listen_patch_pending_ = false;
    int64_t talk_started_ms_ = 0;
    int64_t talk_pressed_ms_ = 0;  // 开始处理这次按下的时刻（排队晚处理的按键，按下到这之前的那段没录上）
    std::atomic<int> audio_fetching_{0};  // 后台取回复语音的任务数
    int64_t released_ms_ = 0;     // 松开圆键的时刻
    bool first_talk_ = true;      // 这次醒来后的第一句话（上报醒来到“嘀”用了多久）
    // 联网查询（后端交给 Claude Sonnet 在后台查）：醒着等结果，查好了显示并朗读
    std::string task_id_;
    int task_poll_ms_ = 2000;
    int64_t task_next_poll_ms_ = 0;
    int64_t task_deadline_ms_ = 0;
    // 页面小动画（Claude 页的小人）：后端在帧头 X-Anim 里给区域、帧数、间隔，设备循环局刷这一块
    uint8_t* anim_frames_ = nullptr;
    std::string anim_hash_;
    size_t anim_len_ = 0;  // anim_frames_ 的字节数（帧数 × 每帧大小），尺寸变了要重新下载
    int anim_rect_[4] = {0, 0, 0, 0};
    int anim_n_ = 0;
    int anim_ms_ = 1500;
    int anim_screen_ = -1;
    int anim_idx_ = 0;
    int64_t anim_next_ms_ = 0;
    int64_t anim_until_ms_ = 0;
    bool sticky_ = false;     // 当前页不自动回首页（帧头 X-Sticky）
    int idle_target_ = 0;     // 没人操作时回到哪一屏（看完 Claude 提醒后回 Claude 页）
    int64_t last_activity_ms_ = 0;
    int64_t last_status_ms_ = 0;
    int64_t last_retry_ms_ = 0;
    uint8_t* patch_listen_ = nullptr;
    uint8_t* patch_think_ = nullptr;
    // “思考中”状态条在后台任务里局刷，和上传录音同时进行（局刷要等屏幕 0.5–0.8 秒）
    SemaphoreHandle_t patch_done_ = nullptr;
    const uint8_t* patch_bits_ = nullptr;
    bool patch_running_ = false;
    int patch_rect_[4] = {0, 236, 400, 64};
};
