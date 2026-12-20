#pragma once

// Wi-Fi、服务器地址和设备令牌放在 fridge_config_local.h（不进 git）。
// 生成方法：在冰箱后端 server 目录运行
//   .venv\Scripts\python -m app.firmware_config C:\dev\note4\fridge-firmware
// 然后在生成的文件里填上 Wi-Fi 名称和密码。
#if defined(NOTE4_GENERIC)
// 通用固件（idf.py -B build-generic -DNOTE4_GENERIC=1 build）：Wi-Fi、后端地址和令牌都不编译进去，
// 插到装了后端的电脑上用 USB 配对写进 NVS（pair.h）。NOTE4 移动工作助手只用这一种。
#define FRIDGE_WIFI_SSID ""
#define FRIDGE_WIFI_PASSWORD ""
#define FRIDGE_SERVER_MDNS ""
#define FRIDGE_SERVER_IP ""
#define FRIDGE_SERVER_PORT 8781
#define FRIDGE_DEVICE_TOKEN ""
#elif __has_include("fridge_config_local.h")
#include "fridge_config_local.h"
#else
#error "main/fridge_config_local.h is missing: run `python -m app.firmware_config C:\\dev\\note4\\fridge-firmware` in fridge/server, then fill in the Wi-Fi SSID and password"
#endif

// 备用 Wi-Fi 名称（和 FRIDGE_WIFI_PASSWORD 同一个密码），例如 {"Home-2.4G", "Home-Ext"}。老的配置文件里没有这一行
#ifndef FRIDGE_WIFI_EXTRA_SSIDS
#define FRIDGE_WIFI_EXTRA_SSIDS {}
#endif

#define FRIDGE_AUDIO_RATE 16000

// 喇叭：办公室用，完全不出声。提醒到点只亮屏、闪指示灯；按住圆键说话时指示灯亮着，不“嘀”。
// 改成 1 恢复提示音和放音（voice.cc 的 Beep / PlayAsync）
#define FRIDGE_SPEAKER 0

// 交互参数
#define FRIDGE_IDLE_SLEEP_MS 60000       // 用电池时无操作多久后进入深睡
#define FRIDGE_IDLE_HOME_MS 45000        // 无操作多久后自动回首页
#define FRIDGE_PTT_MIN_MS 350            // 圆键按住超过这个时间才算说话，否则算单击
#define FRIDGE_MAX_RECORD_S 30
#define FRIDGE_FULL_REFRESH_EVERY 8      // 每多少次局刷补一次全刷
