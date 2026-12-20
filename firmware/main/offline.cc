#include "offline.h"

#include <algorithm>
#include <cstring>
#include <string>
#include <vector>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "store.h"

namespace offline {
namespace {

constexpr char kTag[] = "offline";
constexpr int64_t kHistoryWindowS = 600;  // 和后端一样：10 分钟内的对话算上下文
constexpr int kHistoryTurns = 3;          // 最多带几轮
constexpr size_t kOutboxMax = 60 * 1024;  // flash 里一份 64 KB

Kit g_kit;
bool g_loaded = false;
bool g_tried = false;

void* JsonMalloc(size_t size) {
    return heap_caps_malloc_prefer(size, 2, MALLOC_CAP_SPIRAM, MALLOC_CAP_8BIT);
}

void JsonFree(void* p) { heap_caps_free(p); }

std::string Str(const cJSON* obj, const char* key) {
    const cJSON* v = cJSON_GetObjectItem(obj, key);
    return cJSON_IsString(v) ? v->valuestring : "";
}

bool Parse(const char* json, Kit* kit) {
    cJSON* root = cJSON_Parse(json);
    if (root == nullptr) return false;
    Kit k;
    k.v = Str(root, "v");
    k.host = Str(root, "host");
    k.key = Str(root, "key");
    k.asr = Str(root, "asr");
    k.tts = Str(root, "tts");
    k.chat = Str(root, "chat");
    k.voice = Str(root, "voice");
    k.last_break = cJSON_IsTrue(cJSON_GetObjectItem(root, "pomodoro_last_break"));
    const cJSON* screens = cJSON_GetObjectItem(root, "screens");
    const cJSON* it = nullptr;
    cJSON_ArrayForEach(it, screens) {
        if (cJSON_IsString(it)) k.screens.emplace_back(it->valuestring);
    }
    const cJSON* request = cJSON_GetObjectItem(root, "request");
    if (cJSON_IsObject(request)) {
        char* text = cJSON_PrintUnformatted(request);
        if (text != nullptr) {
            k.request = text;
            cJSON_free(text);
        }
    }
    cJSON_Delete(root);
    if (k.v.empty() || k.host.empty() || k.key.empty() || k.asr.empty() || k.tts.empty() || k.chat.empty() ||
        k.request.find("{{TEXT}}") == std::string::npos) {
        return false;
    }
    if (k.voice.empty()) k.voice = "stella";
    *kit = std::move(k);
    return true;
}

// s 里第一个 from 换成 to
void ReplaceFirst(std::string* s, const char* from, const std::string& to) {
    const size_t pos = s->find(from);
    if (pos != std::string::npos) s->replace(pos, std::strlen(from), to);
}

// JSON 字符串里的内容（不带两边的引号）
std::string Escape(const std::string& s) {
    cJSON* str = cJSON_CreateString(s.c_str());
    char* printed = str ? cJSON_PrintUnformatted(str) : nullptr;
    std::string out = printed && std::strlen(printed) >= 2 ? std::string(printed + 1, std::strlen(printed) - 2) : "";
    cJSON_free(printed);
    cJSON_Delete(str);
    return out;
}

// outbox：{"seq": n, "items": [...]}
cJSON* LoadOutbox() {
    size_t len = 0;
    uint8_t* data = store::Load(store::Region::kOutbox, &len);
    cJSON* root = data ? cJSON_Parse(reinterpret_cast<const char*>(data)) : nullptr;
    heap_caps_free(data);
    if (!cJSON_IsObject(root)) {
        cJSON_Delete(root);
        root = cJSON_CreateObject();
    }
    if (!cJSON_IsArray(cJSON_GetObjectItem(root, "items"))) {
        cJSON_DeleteItemFromObject(root, "items");
        cJSON_AddItemToObject(root, "items", cJSON_CreateArray());
    }
    if (!cJSON_IsNumber(cJSON_GetObjectItem(root, "seq"))) {
        cJSON_DeleteItemFromObject(root, "seq");
        cJSON_AddNumberToObject(root, "seq", 0);
    }
    return root;
}

bool SaveOutbox(cJSON* root) {
    cJSON* items = cJSON_GetObjectItem(root, "items");
    char* text = cJSON_PrintUnformatted(root);
    // 太多了（电脑很久没开）：丢掉最早的，别让新的存不进去
    while (text != nullptr && std::strlen(text) > kOutboxMax && cJSON_GetArraySize(items) > 1) {
        ESP_LOGW(kTag, "outbox full, dropping the oldest item");
        cJSON_DeleteItemFromArray(items, 0);
        cJSON_free(text);
        text = cJSON_PrintUnformatted(root);
    }
    if (text == nullptr) return false;
    const bool ok = cJSON_GetArraySize(items) == 0
                        ? (store::Erase(store::Region::kOutbox), true)
                        : store::Save(store::Region::kOutbox, reinterpret_cast<const uint8_t*>(text), std::strlen(text));
    cJSON_free(text);
    return ok;
}

}  // namespace

void InitJsonHooks() {
    cJSON_Hooks hooks = {JsonMalloc, JsonFree};
    cJSON_InitHooks(&hooks);
}

bool Ready() {
    if (g_loaded) return true;
    if (g_tried) return false;
    g_tried = true;
    size_t len = 0;
    uint8_t* data = store::Load(store::Region::kKit, &len);
    if (data == nullptr) return false;
    g_loaded = Parse(reinterpret_cast<const char*>(data), &g_kit);
    heap_caps_free(data);
    if (g_loaded) ESP_LOGI(kTag, "offline kit %s loaded (%u bytes)", g_kit.v.c_str(), static_cast<unsigned>(len));
    return g_loaded;
}

const Kit& Get() { return g_kit; }

std::string Version() { return Ready() ? g_kit.v : ""; }

bool Install(const uint8_t* json, size_t len) {
    std::string text(reinterpret_cast<const char*>(json), len);
    Kit k;
    if (!Parse(text.c_str(), &k)) {
        ESP_LOGW(kTag, "offline kit rejected");
        return false;
    }
    if (!store::Save(store::Region::kKit, json, len)) return false;
    g_kit = std::move(k);
    g_loaded = g_tried = true;
    ESP_LOGI(kTag, "offline kit %s installed (%u bytes)", g_kit.v.c_str(), static_cast<unsigned>(len));
    return true;
}

void Remove() {
    size_t len = 0;
    uint8_t* data = store::Load(store::Region::kKit, &len);
    const bool stored = data != nullptr;
    heap_caps_free(data);
    if (!stored && !g_loaded) return;
    store::Erase(store::Region::kKit, /*wipe=*/true);  // 整块擦掉，key 不留在 flash 里
    g_kit = Kit();
    g_loaded = false;
    g_tried = true;
    ESP_LOGI(kTag, "offline kit removed");
}

int ScreenOf(const char* page) {
    if (page == nullptr || !Ready()) return -1;
    for (size_t i = 0; i < g_kit.screens.size(); ++i) {
        if (g_kit.screens[i] == page) return static_cast<int>(i);
    }
    return -1;
}

std::string BuildRequest(const std::string& now_text, const std::string& history, const std::string& text) {
    std::string body = g_kit.request;
    ReplaceFirst(&body, "{{NOW}}", Escape(now_text));
    ReplaceFirst(&body, "{{HISTORY}}", Escape(history));
    ReplaceFirst(&body, "{{TEXT}}", Escape(text));
    return body;
}

bool EmptyValue(const cJSON* v) {
    return v == nullptr || cJSON_IsNull(v) || (cJSON_IsString(v) && v->valuestring[0] == '\0');
}

// DeepSeek V4.1-Flash-1214 起会并行调用工具：一句话里的几件事可能拆成几次 respond。和后端 llm._merge_results
// 一样合成一个：一模一样的只算一次；列表接起来；回复按顺序拼（重复的去掉）；其他字段取第一个不是空的。
cJSON* ParseRespond(const HttpResult& r) {
    if (r.body == nullptr) return nullptr;
    cJSON* root = cJSON_Parse(reinterpret_cast<const char*>(r.body));
    cJSON* content = root ? cJSON_GetObjectItem(root, "content") : nullptr;
    std::vector<cJSON*> inputs;
    std::vector<std::string> seen;
    cJSON* block = nullptr;
    cJSON_ArrayForEach(block, content) {
        if (Str(block, "type") != "tool_use" || Str(block, "name") != "respond") continue;
        cJSON* input = cJSON_GetObjectItem(block, "input");
        if (!cJSON_IsObject(input) || !cJSON_IsString(cJSON_GetObjectItem(input, "reply"))) continue;
        char* printed = cJSON_PrintUnformatted(input);
        std::string key = printed != nullptr ? printed : "";
        cJSON_free(printed);
        if (std::find(seen.begin(), seen.end(), key) != seen.end()) continue;
        seen.push_back(std::move(key));
        inputs.push_back(input);
    }
    if (inputs.empty()) {
        cJSON_Delete(root);
        return nullptr;
    }
    if (inputs.size() > 1) ESP_LOGI(kTag, "merging %u respond calls", static_cast<unsigned>(inputs.size()));
    cJSON* merged = cJSON_Duplicate(inputs[0], true);
    std::vector<std::string> replies;
    for (cJSON* input : inputs) {
        const std::string reply = Str(input, "reply");
        if (!reply.empty() && std::find(replies.begin(), replies.end(), reply) == replies.end()) {
            replies.push_back(reply);
        }
        if (input == inputs[0]) continue;
        cJSON* field = nullptr;
        cJSON_ArrayForEach(field, input) {
            const char* name = field->string;
            if (name == nullptr || std::strcmp(name, "reply") == 0) continue;
            cJSON* have = cJSON_GetObjectItem(merged, name);
            if (cJSON_IsArray(field) && cJSON_IsArray(have)) {
                cJSON* item = nullptr;
                cJSON_ArrayForEach(item, field) cJSON_AddItemToArray(have, cJSON_Duplicate(item, true));
            } else if (EmptyValue(have) && !EmptyValue(field)) {
                cJSON* copy = cJSON_Duplicate(field, true);
                if (have != nullptr) {
                    cJSON_ReplaceItemInObject(merged, name, copy);
                } else {
                    cJSON_AddItemToObject(merged, name, copy);
                }
            }
        }
    }
    std::string reply;
    for (const std::string& part : replies) reply += part;
    cJSON_ReplaceItemInObject(merged, "reply", cJSON_CreateString(reply.c_str()));
    cJSON_Delete(root);
    return merged;
}

std::string AddItem(int64_t t, const std::string& text, const std::string& reply, const cJSON* result) {
    cJSON* root = LoadOutbox();
    cJSON* seq = cJSON_GetObjectItem(root, "seq");
    const int n = seq->valueint + 1;
    cJSON_SetNumberValue(seq, n);
    char id[32];
    std::snprintf(id, sizeof(id), "%lld-%d", static_cast<long long>(t), n % 1000);
    cJSON* item = cJSON_CreateObject();
    cJSON_AddStringToObject(item, "id", id);
    cJSON_AddNumberToObject(item, "t", static_cast<double>(t));
    cJSON_AddStringToObject(item, "text", text.c_str());
    cJSON_AddStringToObject(item, "reply", reply.c_str());
    cJSON_AddItemToObject(item, "result", cJSON_Duplicate(result, true));
    cJSON_AddItemToArray(cJSON_GetObjectItem(root, "items"), item);
    const bool ok = SaveOutbox(root);
    cJSON_Delete(root);
    ESP_LOGI(kTag, "offline item %s saved: %s", id, ok ? "ok" : "FAILED");
    return ok ? id : "";
}

int ItemCount() {
    cJSON* root = LoadOutbox();
    const int n = cJSON_GetArraySize(cJSON_GetObjectItem(root, "items"));
    cJSON_Delete(root);
    return n;
}

std::string SyncBody() {
    cJSON* root = LoadOutbox();
    cJSON* body = cJSON_CreateObject();
    cJSON_AddItemToObject(body, "items", cJSON_DetachItemFromObject(root, "items"));
    char* text = cJSON_PrintUnformatted(body);
    std::string out = text ? text : "{\"items\":[]}";
    cJSON_free(text);
    cJSON_Delete(body);
    cJSON_Delete(root);
    return out;
}

void DropItems(const std::vector<std::string>& ids) {
    if (ids.empty()) return;
    cJSON* root = LoadOutbox();
    cJSON* items = cJSON_GetObjectItem(root, "items");
    for (int i = cJSON_GetArraySize(items) - 1; i >= 0; --i) {
        const std::string id = Str(cJSON_GetArrayItem(items, i), "id");
        if (std::find(ids.begin(), ids.end(), id) != ids.end()) cJSON_DeleteItemFromArray(items, i);
    }
    SaveOutbox(root);
    cJSON_Delete(root);
}

std::string History(int64_t now) {
    cJSON* root = LoadOutbox();
    cJSON* items = cJSON_GetObjectItem(root, "items");
    std::vector<std::string> parts;
    const int n = cJSON_GetArraySize(items);
    for (int i = std::max(0, n - kHistoryTurns); i < n; ++i) {
        const cJSON* it = cJSON_GetArrayItem(items, i);
        const cJSON* t = cJSON_GetObjectItem(it, "t");
        if (!cJSON_IsNumber(t) || now - static_cast<int64_t>(t->valuedouble) > kHistoryWindowS) continue;
        parts.push_back("用户：" + Str(it, "text"));
        parts.push_back("你：" + Str(it, "reply"));
    }
    cJSON_Delete(root);
    if (parts.empty()) return "";
    std::string out = "最近对话：";
    for (size_t i = 0; i < parts.size(); ++i) out += (i ? " / " : "") + parts[i];
    return out;
}

}  // namespace offline
