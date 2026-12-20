#pragma once

#include <cstddef>
#include <cstdint>

// 在 storage 分区里按固定槽位存小文件（字模包、状态条位图）。NVS 只有 16 KB 放不下。
// 每个槽 16 KB：魔数 + 长度 + CRC32 + 数据。
namespace blobstore {

enum Slot : int {
    kGlyphs = 0,
    kPatchListen = 1,
    kPatchThink = 2,
    kSlotCount = 8,
};

constexpr size_t kSlotSize = 16 * 1024;
constexpr size_t kMaxData = kSlotSize - 12;

bool Write(Slot slot, const uint8_t* data, size_t len);
// 读到 out（容量 cap），返回实际长度；不存在或校验失败返回 0
size_t Read(Slot slot, uint8_t* out, size_t cap);
uint32_t Crc(const uint8_t* data, size_t len);

}  // namespace blobstore
