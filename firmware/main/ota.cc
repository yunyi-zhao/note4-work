#include "ota.h"

#include <algorithm>
#include <cstdio>
#include <cstring>

#include "esp_app_desc.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "mbedtls/sha256.h"
#include "net.h"
#include "nvs.h"

namespace ota {
namespace {

constexpr char kTag[] = "ota";
constexpr char kNvsNs[] = "ota";
constexpr size_t kDescOffset = 32;  // esp_image_header_t（24 字节）+ 第一个段头（8 字节）之后就是 esp_app_desc_t
constexpr size_t kChunk = 4096;

// 记一次尝试：同一个版本累计次数，换了版本从 1 开始
void NoteAttempt(const std::string& version) {
    nvs_handle_t h;
    if (nvs_open(kNvsNs, NVS_READWRITE, &h) != ESP_OK) return;
    char old[40] = {};
    size_t sz = sizeof(old);
    uint8_t n = 0;
    const bool same = nvs_get_str(h, "ver", old, &sz) == ESP_OK && version == old;
    if (same) nvs_get_u8(h, "n", &n);
    nvs_set_str(h, "ver", version.c_str());
    nvs_set_u8(h, "n", static_cast<uint8_t>(std::min(255, n + 1)));
    nvs_commit(h);
    nvs_close(h);
}

void ToHex(const uint8_t* d, size_t n, char* out) {
    for (size_t i = 0; i < n; ++i) std::snprintf(out + 2 * i, 3, "%02x", d[i]);
}

}  // namespace

const char* Version() { return esp_app_get_description()->version; }

namespace {
bool Stamp(const std::string& v) {  // YYYYMMDD.HHMMSS
    if (v.size() != 15 || v[8] != '.') return false;
    for (size_t i = 0; i < v.size(); ++i) {
        if (i != 8 && (v[i] < '0' || v[i] > '9')) return false;
    }
    return true;
}
}  // namespace

bool IsNewer(const std::string& version) {
    const std::string cur = Version();
    return Stamp(version) && Stamp(cur) && version > cur;
}

bool PendingVerify() {
    const esp_partition_t* running = esp_ota_get_running_partition();
    esp_ota_img_states_t state;
    return running != nullptr && esp_ota_get_state_partition(running, &state) == ESP_OK &&
           state == ESP_OTA_IMG_PENDING_VERIFY;
}

void MarkValid() {
    if (esp_ota_mark_app_valid_cancel_rollback() == ESP_OK) {
        ESP_LOGI(kTag, "firmware %s confirmed (reached the server)", Version());
    }
}

void RollBack() {
    ESP_LOGW(kTag, "firmware %s never reached the server: rolling back", Version());
    esp_ota_mark_app_invalid_rollback_and_reboot();
    esp_restart();  // 上面只有在没有可退回的旧版本时才会返回
}

bool ShouldTry(const std::string& version) {
    nvs_handle_t h;
    if (nvs_open(kNvsNs, NVS_READONLY, &h) != ESP_OK) return true;  // 还没试过任何版本
    char old[40] = {};
    size_t sz = sizeof(old);
    uint8_t n = 0;
    const bool same = nvs_get_str(h, "ver", old, &sz) == ESP_OK && version == old;
    nvs_get_u8(h, "n", &n);
    nvs_close(h);
    if (same && n >= kMaxTries) {
        ESP_LOGW(kTag, "firmware %s already tried %d times, skipping", version.c_str(), n);
        return false;
    }
    return true;
}

// 后端只是“提供”新固件：真正决定装不装的是这里的检查和 esp_ota_end 里的签名校验
// （CONFIG_SECURE_SIGNED_APPS_NO_SECURE_BOOT：新固件必须用和正在跑的这个同一把私钥签过名，见 firmware/README.md）
bool Install(Net& net, const Offer& offer) {
    if (!IsNewer(offer.version)) {
        ESP_LOGW(kTag, "refusing %s: not newer than %s", offer.version.c_str(), Version());
        return false;
    }
    const esp_partition_t* part = esp_ota_get_next_update_partition(nullptr);
    if (part == nullptr || offer.size > part->size) {
        ESP_LOGE(kTag, "no OTA slot for %u bytes", static_cast<unsigned>(offer.size));
        return false;
    }
    NoteAttempt(offer.version);
    ESP_LOGI(kTag, "downloading %s (%u bytes) -> %s", offer.version.c_str(), static_cast<unsigned>(offer.size),
             part->label);

    HttpResult r;  // 整个镜像先下到 PSRAM（约 1.2 MB），下完整了再动 Flash
    if (!net.Get(offer.url, &r, 30000) || r.status != 200 || r.len != offer.size) {
        ESP_LOGE(kTag, "download failed (status %d, %u bytes)", r.status, static_cast<unsigned>(r.len));
        return false;
    }

    // 先看是不是本工程、是不是说好的那个版本，免得把别的东西写进程序槽
    esp_app_desc_t desc = {};
    if (r.len < kDescOffset + sizeof(desc) || r.body[0] != 0xE9) {
        ESP_LOGE(kTag, "not an ESP image");
        return false;
    }
    std::memcpy(&desc, r.body + kDescOffset, sizeof(desc));
    if (desc.magic_word != ESP_APP_DESC_MAGIC_WORD ||
        std::strncmp(desc.project_name, esp_app_get_description()->project_name, sizeof(desc.project_name)) != 0 ||
        offer.version != std::string(desc.version, strnlen(desc.version, sizeof(desc.version)))) {
        ESP_LOGE(kTag, "image mismatch: project '%.32s' version '%.32s'", desc.project_name, desc.version);
        return false;
    }

    // 写入另一个槽，边写边算 SHA-256（经内部 RAM 中转，不让 Flash 驱动直接读 PSRAM）
    auto* buf = static_cast<uint8_t*>(heap_caps_malloc(kChunk, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    if (buf == nullptr) return false;
    esp_ota_handle_t h = 0;
    esp_err_t err = esp_ota_begin(part, offer.size, &h);  // 只擦镜像大小那么多
    if (err != ESP_OK) {
        ESP_LOGE(kTag, "esp_ota_begin: %s", esp_err_to_name(err));
        heap_caps_free(buf);
        return false;
    }
    mbedtls_sha256_context sha;
    mbedtls_sha256_init(&sha);
    mbedtls_sha256_starts(&sha, 0);
    for (size_t off = 0; off < r.len && err == ESP_OK; off += kChunk) {
        const size_t n = std::min(kChunk, r.len - off);
        std::memcpy(buf, r.body + off, n);
        mbedtls_sha256_update(&sha, buf, n);
        err = esp_ota_write(h, buf, n);
    }
    uint8_t digest[32];
    mbedtls_sha256_finish(&sha, digest);
    mbedtls_sha256_free(&sha);
    heap_caps_free(buf);
    if (err != ESP_OK) {
        ESP_LOGE(kTag, "esp_ota_write: %s", esp_err_to_name(err));
        esp_ota_abort(h);
        return false;
    }
    char hex[65];
    ToHex(digest, sizeof(digest), hex);
    if (offer.sha256 != hex) {
        ESP_LOGE(kTag, "SHA-256 mismatch: got %s", hex);
        esp_ota_abort(h);
        return false;
    }
    err = esp_ota_end(h);  // 再按镜像自带的校验和 / 哈希验一遍
    if (err == ESP_OK) err = esp_ota_set_boot_partition(part);
    if (err != ESP_OK) {
        ESP_LOGE(kTag, "finish failed: %s", esp_err_to_name(err));
        return false;
    }
    ESP_LOGI(kTag, "firmware %s written to %s, restart to boot it", offer.version.c_str(), part->label);
    return true;
}

}  // namespace ota
