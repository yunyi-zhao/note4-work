#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

class ZectrixCanvas;

// 设备自己画中文（电脑不在线时的回复页、提醒页、“电脑离线”页脚）。字库由后端生成（app/offline.py build_font_pack：
// GB2312 + ASCII，16 px 常规和 20 px 粗体），/config 的 "font" 是版本号，变了就下载存进 storage 分区，只取一次。
namespace cjk {

enum Size { kSmall = 0, kLarge = 1 };

bool Ready();                      // 字库在（需要时从 flash 读进 PSRAM）
const std::string& Version();      // 存着的字库版本（NVS），没有时为空
// 校验格式、存进 flash 和 NVS、加载
bool Install(const uint8_t* data, size_t len, const std::string& version);

int Height(Size s);                // 字形格子的高度
int LineHeight(Size s);            // 建议行距
int Width(const std::string& utf8, Size s);
// 在 (x, y)（字形格子左上角）画一行字，返回画完后的 x。white=true 画白字（黑底上用）
int Draw(ZectrixCanvas& c, int x, int y, const std::string& utf8, Size s, bool white = false);
// 按字折行（中文没有空格分词），超出行数时最后一行末尾换成省略号
std::vector<std::string> Wrap(const std::string& utf8, Size s, int max_w, int max_lines);

// 取 UTF-8 里的下一个字（码位），p 前进；坏字节当一个字节跳过
uint32_t NextCodepoint(const char*& p, const char* end);
// 截到不超过 max_bytes 字节，不截断一个字
std::string TruncateUtf8(const std::string& s, size_t max_bytes);

}  // namespace cjk
