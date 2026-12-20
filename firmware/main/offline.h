#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include "cJSON.h"
#include "net.h"

// 电脑（后端）不在线时设备自己干活：后端平时把“离线包”推过来（/config 的 "offline" 是版本号），里面有 DeepSeek key、
// 提示词、respond 工具结构、数据快照和页面列表（后端 app/offline.py）。连不上后端时设备拿它直接调 DeepSeek，
// 说过的话和 AI 的结构化结果存进 flash（outbox），电脑回来后 POST /api/device/offline/sync 补交，后端按说话的时刻执行。
namespace offline {

struct Kit {
    std::string v;
    std::string host;
    std::string key;
    std::string asr;
    std::string tts;
    std::string chat;
    std::string voice;
    std::vector<std::string> screens;  // 每一屏是哪一页（home / todos / …）
    bool last_break = false;           // 番茄钟最后一轮后也休息
    std::string request;               // AI 请求体 JSON，里面有 {{NOW}} {{HISTORY}} {{TEXT}}
};

// cJSON 的内存优先用 PSRAM（离线包、AI 回复几十 KB，节点很多，内部 RAM 不够分）
void InitJsonHooks();

bool Ready();                  // 有离线包（第一次调用时从 flash 读）
const Kit& Get();
std::string Version();         // 存着的离线包版本；没有为空
bool Install(const uint8_t* json, size_t len);
void Remove();                 // 设置里关掉了离线模式：连 key 一起删掉
int ScreenOf(const char* page);  // 这一页是第几屏，没有返回 -1

// AI 请求体：占位符换成现在的时间、最近的离线对话和这句话（按 JSON 字符串转义）
std::string BuildRequest(const std::string& now_text, const std::string& history, const std::string& text);
// 从 AI 的回复里取出 respond 工具的参数（结构同后端 AssistantResult）；调用方 cJSON_Delete，失败 nullptr
cJSON* ParseRespond(const HttpResult& r);

// 离线时说过的话：存进 flash，返回条目 id（失败为空）
std::string AddItem(int64_t t, const std::string& text, const std::string& reply, const cJSON* result);
int ItemCount();
std::string SyncBody();        // {"items":[{"id","t","text","reply","result"}…]}
void DropItems(const std::vector<std::string>& ids);
std::string History(int64_t now);  // “最近对话：用户：… / 你：…”（10 分钟内的离线对话），没有就空

}  // namespace offline
