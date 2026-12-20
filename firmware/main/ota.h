#pragma once

#include <cstddef>
#include <string>

class Net;

// 无线更新固件。
// 版本号 = 编译时写进工程根目录 version.txt 的时间戳（如 20261129.193015，控制台编译时自动写），
// 随 X-Fw 头报给后端；后端推送了更新的版本时，/config 里会有 "ota"。
// 新固件装进另一个程序槽后重启，第一次启动处于“待确认”：连上后端才确认（MarkValid），
// 连不上就退回旧版本（RollBack；启动就崩溃时由引导程序自动退回）。同一个版本最多试 kMaxTries 次，
// 免得一个坏版本每次同步都去下一遍。
namespace ota {

constexpr int kMaxTries = 3;  // 下载失败、校验失败、装上后被退回都算一次
constexpr int kMinBattery = 30;  // 不插 USB 时电量低于这个不更新（写 Flash 途中掉电就白下了）

struct Offer {
    std::string version;
    std::string url;
    std::string sha256;  // 整个 .bin 的 SHA-256，小写十六进制
    size_t size = 0;
    bool valid() const { return !version.empty() && !url.empty() && size > 0 && sha256.size() == 64; }
};

const char* Version();
// version 比正在跑的新（两个都是 YYYYMMDD.HHMMSS 才算）。只升级不降级：冒充后端的人推不回有漏洞的旧版本
bool IsNewer(const std::string& version);
bool PendingVerify();  // 这次是无线更新后的第一次启动，还没确认
void MarkValid();
[[noreturn]] void RollBack();
bool ShouldTry(const std::string& version);
// 下载、校验、写进另一个程序槽并设为下次启动。成功后由调用方重启
bool Install(Net& net, const Offer& offer);

}  // namespace ota
