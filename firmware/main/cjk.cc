#include "cjk.h"

#include <algorithm>
#include <cstring>

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "nvs.h"
#include "store.h"
#include "zectrix_canvas.h"

namespace cjk {
namespace {

constexpr char kTag[] = "cjk";
constexpr char kNvsNs[] = "offline";

struct SizeInfo {
    int h = 0;
    int row_bytes = 0;
    int line_h = 0;
    const uint8_t* widths = nullptr;
    const uint8_t* bitmaps = nullptr;
};

struct Font {
    uint8_t* data = nullptr;
    size_t len = 0;
    int count = 0;
    const uint16_t* cps = nullptr;  // 可能没对齐，按字节读
    SizeInfo sizes[2];
    int nsizes = 0;
};

Font g_font;
bool g_tried = false;
std::string g_version;
bool g_version_loaded = false;

uint16_t Rd16(const uint8_t* p) { return static_cast<uint16_t>(p[0] | (p[1] << 8)); }
uint32_t Rd32(const uint8_t* p) { return p[0] | (p[1] << 8) | (p[2] << 16) | (static_cast<uint32_t>(p[3]) << 24); }

// 检查格式并建立索引（不拷贝数据）
bool Parse(uint8_t* data, size_t len, Font* f) {
    if (len < 8 || std::memcmp(data, "NFP1", 4) != 0) return false;
    const int n = Rd16(data + 4);
    const int m = data[6];
    if (n <= 0 || m <= 0 || m > 2) return false;
    const size_t cps_off = 8 + 8 * static_cast<size_t>(m);
    if (cps_off + 2 * static_cast<size_t>(n) > len) return false;
    for (int i = 0; i < m; ++i) {
        const uint8_t* e = data + 8 + 8 * i;
        SizeInfo& s = f->sizes[i];
        s.h = e[0];
        s.row_bytes = e[1];
        s.line_h = e[2];
        const uint32_t off = Rd32(e + 4);
        const size_t need = static_cast<size_t>(n) * (1 + static_cast<size_t>(s.h) * s.row_bytes);
        if (s.h <= 0 || s.row_bytes <= 0 || s.row_bytes > 4 || off > len || need > len - off) return false;  // 不写成 off + need：会溢出绕回
        s.widths = data + off;
        s.bitmaps = data + off + n;
    }
    f->data = data;
    f->len = len;
    f->count = n;
    f->nsizes = m;
    f->cps = reinterpret_cast<const uint16_t*>(data + cps_off);
    return true;
}

int Find(uint32_t cp) {
    if (cp > 0xFFFF) return -1;
    const uint8_t* base = reinterpret_cast<const uint8_t*>(g_font.cps);
    int lo = 0, hi = g_font.count - 1;
    while (lo <= hi) {
        const int mid = (lo + hi) / 2;
        const uint16_t v = Rd16(base + 2 * mid);
        if (v == cp) return mid;
        if (v < cp) lo = mid + 1; else hi = mid - 1;
    }
    return -1;
}

const SizeInfo& Info(Size s) { return g_font.sizes[std::min<int>(s, g_font.nsizes - 1)]; }

// 一个字的前进宽度；字库里没有的字（生僻字、表情）按半个字宽的空白算
int Advance(uint32_t cp, Size s) {
    const SizeInfo& si = Info(s);
    const int k = Find(cp);
    if (k >= 0) return si.widths[k];
    return cp < 0x80 ? si.h / 3 : si.h / 2;
}

}  // namespace

uint32_t NextCodepoint(const char*& p, const char* end) {
    const auto* u = reinterpret_cast<const uint8_t*>(p);
    const uint8_t c = u[0];
    int n = 0;
    uint32_t cp = 0;
    if (c < 0x80) { cp = c; n = 1; }
    else if ((c & 0xE0) == 0xC0) { cp = c & 0x1F; n = 2; }
    else if ((c & 0xF0) == 0xE0) { cp = c & 0x0F; n = 3; }
    else if ((c & 0xF8) == 0xF0) { cp = c & 0x07; n = 4; }
    else { ++p; return 0xFFFD; }
    if (p + n > end) { p = end; return 0xFFFD; }
    for (int i = 1; i < n; ++i) {
        if ((u[i] & 0xC0) != 0x80) { ++p; return 0xFFFD; }
        cp = (cp << 6) | (u[i] & 0x3F);
    }
    p += n;
    return cp;
}

std::string TruncateUtf8(const std::string& s, size_t max_bytes) {
    if (s.size() <= max_bytes) return s;
    size_t cut = max_bytes;
    while (cut > 0 && (static_cast<uint8_t>(s[cut]) & 0xC0) == 0x80) --cut;  // 退到一个字的开头
    return s.substr(0, cut);
}

const std::string& Version() {
    if (!g_version_loaded) {
        g_version_loaded = true;
        nvs_handle_t h;
        if (nvs_open(kNvsNs, NVS_READONLY, &h) == ESP_OK) {
            char buf[32] = {};
            size_t sz = sizeof(buf);
            if (nvs_get_str(h, "font_v", buf, &sz) == ESP_OK) g_version = buf;
            nvs_close(h);
        }
    }
    return g_version;
}

bool Ready() {
    if (g_font.data != nullptr) return true;
    if (g_tried || Version().empty()) return false;
    g_tried = true;
    size_t len = 0;
    uint8_t* data = store::Load(store::Region::kFont, &len);
    if (data == nullptr) return false;
    if (!Parse(data, len, &g_font)) {
        heap_caps_free(data);
        ESP_LOGW(kTag, "stored font pack is broken");
        return false;
    }
    ESP_LOGI(kTag, "font loaded: %d glyphs, %u bytes", g_font.count, static_cast<unsigned>(len));
    return true;
}

bool Install(const uint8_t* data, size_t len, const std::string& version) {
    auto* copy = static_cast<uint8_t*>(heap_caps_malloc(len, MALLOC_CAP_SPIRAM));
    if (copy == nullptr) return false;
    std::memcpy(copy, data, len);
    Font f;
    if (!Parse(copy, len, &f) || !store::Save(store::Region::kFont, copy, len)) {
        heap_caps_free(copy);
        ESP_LOGW(kTag, "font pack rejected (%u bytes)", static_cast<unsigned>(len));
        return false;
    }
    nvs_handle_t h;
    if (nvs_open(kNvsNs, NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_str(h, "font_v", version.c_str());
        nvs_commit(h);
        nvs_close(h);
    }
    heap_caps_free(g_font.data);
    g_font = f;
    g_version = version;
    g_version_loaded = true;
    g_tried = true;
    ESP_LOGI(kTag, "font installed: %d glyphs, %u bytes", f.count, static_cast<unsigned>(len));
    return true;
}

int Height(Size s) { return Ready() ? Info(s).h : 16; }
int LineHeight(Size s) { return Ready() ? Info(s).line_h : 20; }

int Width(const std::string& utf8, Size s) {
    if (!Ready()) return 0;
    int w = 0;
    const char* p = utf8.data();
    const char* end = p + utf8.size();
    while (p < end) w += Advance(NextCodepoint(p, end), s);
    return w;
}

int Draw(ZectrixCanvas& c, int x, int y, const std::string& utf8, Size s, bool white) {
    if (!Ready()) return x;
    const SizeInfo& si = Info(s);
    const char* p = utf8.data();
    const char* end = p + utf8.size();
    while (p < end) {
        const uint32_t cp = NextCodepoint(p, end);
        if (cp == '\n') continue;
        const int k = Find(cp);
        if (k < 0) {
            x += Advance(cp, s);
            continue;
        }
        const int w = si.widths[k];
        const uint8_t* g = si.bitmaps + static_cast<size_t>(k) * si.h * si.row_bytes;
        for (int row = 0; row < si.h; ++row) {
            const uint8_t* r = g + row * si.row_bytes;
            for (int col = 0; col < si.row_bytes * 8; ++col) {
                if (r[col / 8] & (0x80 >> (col % 8))) c.Pixel(x + col, y + row, !white);
            }
        }
        x += w;
    }
    return x;
}

std::vector<std::string> Wrap(const std::string& utf8, Size s, int max_w, int max_lines) {
    std::vector<std::string> lines;
    std::string cur;
    int cur_w = 0;
    const char* p = utf8.data();
    const char* end = p + utf8.size();
    while (p < end) {
        const char* start = p;
        const uint32_t cp = NextCodepoint(p, end);
        if (cp == '\r') continue;
        if (cp == '\n') {
            lines.push_back(cur);
            cur.clear();
            cur_w = 0;
            continue;
        }
        const int w = Advance(cp, s);
        if (cur_w + w > max_w && !cur.empty()) {
            lines.push_back(cur);
            cur.clear();
            cur_w = 0;
            if (cp == ' ') continue;
        }
        cur.append(start, p - start);
        cur_w += w;
    }
    lines.push_back(cur);
    if (static_cast<int>(lines.size()) > max_lines && max_lines > 0) {
        lines.resize(max_lines);
        std::string& last = lines.back();
        const int dots = Width("…", s);
        while (!last.empty() && Width(last, s) + dots > max_w) {
            size_t cut = last.size() - 1;
            while (cut > 0 && (static_cast<uint8_t>(last[cut]) & 0xC0) == 0x80) --cut;
            last.resize(cut);
        }
        last += "…";
    }
    return lines;
}

}  // namespace cjk
