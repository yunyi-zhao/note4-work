#include "store.h"

#include <cstring>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_rom_crc.h"

namespace store {
namespace {

constexpr char kTag[] = "store";
constexpr uint32_t kMagic = 0x31475453;       // "STG1"
constexpr uint32_t kFrameMagic = 0x31524D46;  // "FMR1"
constexpr size_t kFrameBytes = 400 * 300 / 8;
constexpr size_t kFrameSlot = 16 * 1024;
constexpr size_t kFramesBase = 0x080000;
constexpr size_t kSector = 4096;

struct Header {
    uint32_t magic;
    uint32_t seq;
    uint32_t len;
    uint32_t crc;
};

struct FrameHeader {
    uint32_t magic;
    uint32_t crc;
    int64_t saved_at;
    char hash[24];
    uint8_t has_clock;
    uint8_t pad[7];
};

struct Layout {
    size_t base;
    size_t size;
    int copies;
};

Layout LayoutOf(Region r) {
    switch (r) {
        case Region::kKit: return {0x020000, 0x20000, 2};
        case Region::kOutbox: return {0x060000, 0x10000, 2};
        case Region::kFont: return {0x100000, 0x140000, 1};
    }
    return {0, 0, 0};
}

const esp_partition_t* Part() {
    static const esp_partition_t* part = esp_partition_find_first(
        ESP_PARTITION_TYPE_DATA, ESP_PARTITION_SUBTYPE_ANY, "storage");
    return part;
}

size_t RoundUp(size_t n) { return (n + kSector - 1) / kSector * kSector; }

// 这一份的头有效（魔数对、长度不越界）就返回 true
bool ReadHeader(const esp_partition_t* p, size_t off, size_t size, Header* h) {
    return esp_partition_read(p, off, h, sizeof(*h)) == ESP_OK && h->magic == kMagic &&
           h->len <= size - sizeof(Header);
}

}  // namespace

bool Save(Region region, const uint8_t* data, size_t len) {
    const esp_partition_t* p = Part();
    const Layout l = LayoutOf(region);
    if (p == nullptr || len + sizeof(Header) > l.size) {
        ESP_LOGW(kTag, "region %d: %u bytes do not fit", static_cast<int>(region), static_cast<unsigned>(len));
        return false;
    }
    // 两份里挑旧的（或者坏的）那份写，序号比两份里最大的再大 1
    uint32_t newest = 0;
    int target = 0;
    uint32_t target_seq = UINT32_MAX;
    for (int i = 0; i < l.copies; ++i) {
        Header h = {};
        const uint32_t seq = ReadHeader(p, l.base + i * l.size, l.size, &h) ? h.seq : 0;  // 坏的当成 0，先写它
        if (seq > newest) newest = seq;
        if (seq < target_seq) {
            target_seq = seq;
            target = i;
        }
    }
    const size_t off = l.base + target * l.size;
    if (esp_partition_erase_range(p, off, RoundUp(len + sizeof(Header))) != ESP_OK) return false;
    Header h = {kMagic, newest + 1, static_cast<uint32_t>(len), esp_rom_crc32_le(0, data, len)};
    const bool ok = esp_partition_write(p, off + sizeof(Header), data, len) == ESP_OK &&
                    esp_partition_write(p, off, &h, sizeof(h)) == ESP_OK;
    if (!ok) ESP_LOGW(kTag, "region %d: write failed", static_cast<int>(region));
    return ok;
}

uint8_t* Load(Region region, size_t* len) {
    *len = 0;
    const esp_partition_t* p = Part();
    const Layout l = LayoutOf(region);
    if (p == nullptr) return nullptr;
    // 序号大的先试；它坏了（CRC 不对）就用另一份
    int order[2] = {0, 1};
    Header hs[2] = {};
    bool oks[2] = {false, false};
    for (int i = 0; i < l.copies; ++i) oks[i] = ReadHeader(p, l.base + i * l.size, l.size, &hs[i]);
    if (l.copies == 2 && oks[1] && (!oks[0] || hs[1].seq > hs[0].seq)) {
        order[0] = 1;
        order[1] = 0;
    }
    for (int k = 0; k < l.copies; ++k) {
        const int i = order[k];
        if (!oks[i]) continue;
        auto* buf = static_cast<uint8_t*>(heap_caps_malloc(hs[i].len + 1, MALLOC_CAP_SPIRAM));
        if (buf == nullptr) return nullptr;
        if (esp_partition_read(p, l.base + i * l.size + sizeof(Header), buf, hs[i].len) == ESP_OK &&
            esp_rom_crc32_le(0, buf, hs[i].len) == hs[i].crc) {
            buf[hs[i].len] = 0;
            *len = hs[i].len;
            return buf;
        }
        heap_caps_free(buf);
    }
    return nullptr;
}

void Erase(Region region, bool wipe) {
    const esp_partition_t* p = Part();
    const Layout l = LayoutOf(region);
    if (p == nullptr) return;
    for (int i = 0; i < l.copies; ++i) esp_partition_erase_range(p, l.base + i * l.size, wipe ? l.size : kSector);
}

bool SaveFrame(int screen, const uint8_t* frame, const FrameInfo& info) {
    const esp_partition_t* p = Part();
    if (p == nullptr || screen < 0 || screen >= kMaxFrames) return false;
    const size_t off = kFramesBase + static_cast<size_t>(screen) * kFrameSlot;
    FrameHeader h = {};
    h.magic = kFrameMagic;
    h.crc = esp_rom_crc32_le(0, frame, kFrameBytes);
    h.saved_at = info.saved_at;
    std::memcpy(h.hash, info.hash, sizeof(h.hash));
    h.hash[sizeof(h.hash) - 1] = 0;
    h.has_clock = info.has_clock;
    return esp_partition_erase_range(p, off, kFrameSlot) == ESP_OK &&
           esp_partition_write(p, off + sizeof(h), frame, kFrameBytes) == ESP_OK &&
           esp_partition_write(p, off, &h, sizeof(h)) == ESP_OK;
}

bool PeekFrame(int screen, FrameInfo* info) {
    const esp_partition_t* p = Part();
    if (p == nullptr || screen < 0 || screen >= kMaxFrames) return false;
    FrameHeader h = {};
    if (esp_partition_read(p, kFramesBase + static_cast<size_t>(screen) * kFrameSlot, &h, sizeof(h)) != ESP_OK ||
        h.magic != kFrameMagic) {
        return false;
    }
    info->saved_at = h.saved_at;
    std::memcpy(info->hash, h.hash, sizeof(info->hash));
    info->hash[sizeof(info->hash) - 1] = 0;
    info->has_clock = h.has_clock;
    return true;
}

bool LoadFrame(int screen, uint8_t* frame, FrameInfo* info) {
    const esp_partition_t* p = Part();
    FrameHeader h = {};
    if (!PeekFrame(screen, info)) return false;
    const size_t off = kFramesBase + static_cast<size_t>(screen) * kFrameSlot;
    return esp_partition_read(p, off, &h, sizeof(h)) == ESP_OK &&
           esp_partition_read(p, off + sizeof(h), frame, kFrameBytes) == ESP_OK &&
           esp_rom_crc32_le(0, frame, kFrameBytes) == h.crc;
}

}  // namespace store
