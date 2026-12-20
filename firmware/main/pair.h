#pragma once

#include <string>

class Net;

// 和电脑配对：后端地址、mDNS 名、端口、设备令牌（= 配对密钥）、电脑名存在 NVS 命名空间 "pair"。
// 没配对过就用编译进来的（fridge_config_local.h）；通用固件（NOTE4_GENERIC）什么都没编译进去，必须先配对。
//
// 配对走 USB 线：设备插到装了后端的电脑上，后端（app/pairing.py）往 USB 串口发一行命令，
//   NOTE4 HELLO        → NOTE4 INFO {"id","fw","paired","name","host","wifi":["已存的 Wi-Fi 名",…]}
//   NOTE4 PAIR {json}  → {"token","host","port","mdns","name","wifi":[{"ssid","pass"}]}，存好回 NOTE4 PAIRED，然后重启
//   NOTE4 UNPAIR       → 清掉配对（Wi-Fi 留着），回 NOTE4 UNPAIRED，然后重启
// 出错回 NOTE4 ERROR <原因>。回复前面有个换行，免得和日志挤在一行。
namespace pair {

struct Config {
    std::string token;
    std::string host;  // 电脑的局域网 IP（配对时的），找不到 mDNS 时用
    std::string mdns;  // 电脑广播的 mDNS 名（不带 .local），电脑换了 IP 也能找到
    std::string name;  // 电脑名，只用来显示
    int port = 8781;
    bool from_nvs = false;  // 是配对写进来的（不是编译进来的）
};

void Load();  // 开机读一次（NVS 已初始化）
const Config& Get();
bool Configured();  // 有令牌，也有地址（IP 或 mDNS 名）

// 开始听 USB 串口上的配对命令（装 USB-Serial-JTAG 驱动，日志也改走驱动）。可以重复调用
void StartUsbListener(Net* net);
// 刚配好 / 解除了配对，主循环该提示一下然后重启。listener 自己 8 秒后也会重启（主循环卡住时）
bool RestartRequested();
const std::string& RestartMessage();

}  // namespace pair
