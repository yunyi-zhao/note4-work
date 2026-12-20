#include "blobstore.h"

#include <cstring>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_rom_crc.h"

namespace blobstore {
namespace {

constexpr char kTag[] = "blob";
constexpr uint32_t kMagic = 0x31424C42;  // "BLB1"

const esp_partition_t* Part() {
    static const esp_partition_t* part = esp_partition_find_first(
        ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, "storage");
    return part;
}

}  // namespace

uint32_t Crc(const uint8_t* data, size_t len) { return esp_rom_crc32_le(0, data, len); }

bool Write(Slot slot, const uint8_t* data, size_t len) {
    const esp_partition_t* p = Part();
    if (p == nullptr || len > kMaxData || slot >= kSlotCount) return false;
    const size_t off = static_cast<size_t>(slot) * kSlotSize;
    if (esp_partition_erase_range(p, off, kSlotSize) != ESP_OK) return false;
    uint32_t header[3] = {kMagic, static_cast<uint32_t>(len), Crc(data, len)};
    bool ok = esp_partition_write(p, off + sizeof(header), data, len) == ESP_OK &&
              esp_partition_write(p, off, header, sizeof(header)) == ESP_OK;  // 头最后写，写一半掉电也不会误读
    if (!ok) ESP_LOGW(kTag, "write slot %d failed", slot);
    return ok;
}

size_t Read(Slot slot, uint8_t* out, size_t cap) {
    const esp_partition_t* p = Part();
    if (p == nullptr || slot >= kSlotCount) return 0;
    const size_t off = static_cast<size_t>(slot) * kSlotSize;
    uint32_t header[3] = {};
    if (esp_partition_read(p, off, header, sizeof(header)) != ESP_OK || header[0] != kMagic ||
        header[1] > kMaxData || header[1] > cap) {
        return 0;
    }
    if (esp_partition_read(p, off + sizeof(header), out, header[1]) != ESP_OK) return 0;
    return Crc(out, header[1]) == header[2] ? header[1] : 0;
}

}  // namespace blobstore
