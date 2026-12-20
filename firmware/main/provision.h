#pragma once

#include <cstdint>
#include <string>

class Net;

// 配网：设备开热点 NOTE4-XXXXXX（WPA2，密码由设备令牌算出，也显示在屏上），手机连上后
// 用小程序或浏览器打开 http://192.168.4.1 选 Wi-Fi、填密码。设备试连，连上了存进 NVS（Net::SaveCredentials）。
//
// 接口（JSON）：
//   GET  /api/info    {"device_id","fw","ssid","state"}
//   GET  /api/scan    {"networks":[{"ssid","rssi","secure","channel"}]}，?refresh=1 重新扫描
//   POST /api/wifi    {"ssid","password"} → 202 {"ok":true,"state":"connecting"}；参数不对 400 {"ok":false,"error"}
//   GET  /api/status  {"state":"idle|connecting|connected|failed","ssid","ip","reason":"wrong_password|not_found|timeout|other|"}
//   GET  /            给没有小程序的人用的网页
namespace provision {

enum class State { kIdle, kConnecting, kConnected, kFailed };

// "NOTE4-" + 设备 id 后 6 位（大写）
std::string ApSsid();
// 热点密码：每次开机随机生成的 10 个字符（显示在屏上），推不出来
std::string ApPassword();

// 开热点和网页服务。Net::StartConnect 必须已经调用过（Wi-Fi 驱动已初始化）。会先扫描一次附近的网络（2–3 秒）
bool Start(Net* net);
// 主循环里经常调用：处理手机提交的账号、判断连上 / 失败 / 超时。连上时已经存好账号
State Poll();
std::string Ssid();    // 正在试 / 刚试过的网络
std::string Reason();  // 失败原因（见上面）
int64_t LastSubmitMs();  // 最近一次手机提交账号的时刻（esp_timer 毫秒），没有为 0

}  // namespace provision
