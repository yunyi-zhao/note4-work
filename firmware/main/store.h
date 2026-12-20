#pragma once

#include <cstddef>
#include <cstdint>

// storage 分区里离线功能用的几块地方（blobstore 只占最前面 128 KB）：
//   0x020000  离线包 A / B（各 128 KB）     电脑不在线时直连 DeepSeek 要用的 key、提示词、数据快照（offline.cc）
//   0x060000  离线时说过的话 A / B（各 64 KB）  电脑回来后补交
//   0x080000  页面缓存，每屏一格 16 KB，共 24 格  电脑不在线时翻页看
//   0x100000  中文字库（1.25 MB）              设备自己画回复页、提醒页（cjk.cc）
// A / B 两份轮着写（头里有序号），写到一半掉电还有上一份；头最后写，写一半的不会被当成有效数据。
namespace store {

enum class Region : uint8_t { kKit, kOutbox, kFont };

// 存一份数据（kKit / kOutbox 两份轮换，kFont 只有一份）
bool Save(Region region, const uint8_t* data, size_t len);
// 读出最新的有效数据：返回 PSRAM 缓冲（调用方 heap_caps_free），len 为长度（多分配了 1 字节的 0，方便当字符串用）；没有返回 nullptr
uint8_t* Load(Region region, size_t* len);
// wipe=true：整块擦掉（离线包里有 key，删的时候不能只擦头）；否则只擦头，数据作废
void Erase(Region region, bool wipe = false);

constexpr int kMaxFrames = 24;
struct FrameInfo {
    int64_t saved_at = 0;  // epoch 秒
    char hash[24] = {};    // 后端的 X-Frame-Hash
    uint8_t has_clock = 0; // 这一页有本地走时的时钟（首页）
};
bool SaveFrame(int screen, const uint8_t* frame, const FrameInfo& info);
// frame 至少 15000 字节
bool LoadFrame(int screen, uint8_t* frame, FrameInfo* info);
bool PeekFrame(int screen, FrameInfo* info);

}  // namespace store
