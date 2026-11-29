// nxmap: export one NX map into a format the Godot client can consume directly.
//
//   nxmap.exe <mapid> <outdir>
//
// Writes:
//   <outdir>/map.json          layer/tile/obj/back/foothold/portal/life metadata
//   <outdir>/img/<key>.png     every bitmap the map references, deduplicated
//
// Bitmaps are decoded through NoLifeNx (which owns the LZ4 + BGRA details) and
// re-encoded as PNG so the Godot side never has to touch compression formats.
#define STB_IMAGE_WRITE_IMPLEMENTATION
#include <stb/stb_image_write.h>

#include <nlnx/nx.hpp>
#include <nlnx/node.hpp>
#include <nlnx/bitmap.hpp>

#include <cstdio>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <sstream>
#include <string>
#include <vector>

namespace fs = std::filesystem;

// nlnx's nx.hpp only declares load_all(), which insists on a fixed set of file
// names next to the exe (Base.nx, Character.nx, ...). For the CN client we ship
// a single self-contained Map.nx plus String.nx, so open them explicitly.
namespace nl { namespace nx { node add_file(std::string name); } }

// CN layout: Map.nx root has one "Map" folder holding Map/<id>.img and the
// merged Back/Tile/Obj asset trees. String.nx has a "String" folder holding
// String/Map.img/<category>/<id>/...
static bool load_cn() {
    nl::node mapfile = nl::nx::add_file("Map.nx");
    if (!mapfile) { std::cerr << "Map.nx not found in the working directory\n"; return false; }
    nl::nx::Map = mapfile["Map"] ? mapfile["Map"] : mapfile;
    nl::node strfile = nl::nx::add_file("String.nx");
    if (strfile) nl::nx::String = strfile["String"] ? strfile["String"] : strfile;
    return true;
}

// 地图 img 的名字一定是 9 位数字 + .img（Back/Tile/Obj 的资源 img 名字不是纯数字）
static bool map_img_name(const std::string & n) {
    if (n.size() != 13 || n.compare(9, 4, ".img") != 0) return false;
    return n.find_first_not_of("0123456789", 0) == 9;
}

// Walk every map img in the merged Map tree, whatever the layout:
//   CN full merge : Map/<id>.img (Map0 flat)
//                   + Map/Map{N}/Map{N}_000.wz/<id>.img（分片 wz 是一个节点，
//                     比旧实现多一层——之前 life/mini-all/portal-all 只扫到 Map0 的
//                     87 张平铺图，全部分片地图被漏掉）
//                   + Map/Map/Map{N}/<id>.img (v83 classic, via the "Map" group)
// 资源 img（Back/Tile/Obj 下的非数字 .img）和 "_Canvas" 服务树整棵跳过。
template <typename Fn>
static void walk_map_node(nl::node n, int depth, Fn & fn) {
    std::string nm = n.name();
    if (map_img_name(nm)) { fn(n); return; }
    if (nm.size() > 4 && nm.compare(nm.size() - 4, 4, ".img") == 0)
        return;                                   // 资源 img：不是地图
    if (nm == "_Canvas" || depth > 6) return;     // 服务树画布不是地图
    for (auto it = n.begin(); it != n.end(); ++it) walk_map_node(*it, depth + 1, fn);
}

template <typename Fn>
static void for_each_map_img(Fn fn) {
    nl::node root = nl::nx::Map;
    walk_map_node(root, 0, fn);
}

static std::string stem_of(const std::string & n) {
    if (n.size() > 4 && n.compare(n.size() - 4, 4, ".img") == 0) return n.substr(0, n.size() - 4);
    return n;
}

static std::string g_outdir;
static std::map<std::string, std::string> g_img_done;  // key -> png filename
static int g_img_written = 0;

static std::string json_escape(const std::string & s) {
    std::string out;
    for (unsigned char c : s) {
        switch (c) {
        case '"':  out += "\\\""; break;
        case '\\': out += "\\\\"; break;
        case '\n': out += "\\n"; break;
        case '\r': out += "\\r"; break;
        case '\t': out += "\\t"; break;
        default:
            if (c < 0x20) { char b[8]; std::snprintf(b, sizeof(b), "\\u%04x", c); out += b; }
            else out += static_cast<char>(c);
        }
    }
    return out;
}

// Converts BGRA into RGBA and writes a PNG.
// NX (converted by NoLifeWzToNx) already stores rows top-down, so no flip here.
static bool write_png(nl::bitmap bmp, const std::string & path) {
    if (!bmp) return false;
    const uint16_t w = bmp.width(), h = bmp.height();
    if (w == 0 || h == 0) return false;
    const auto * src = static_cast<const unsigned char *>(bmp.data());
    std::vector<unsigned char> rgba(static_cast<size_t>(w) * h * 4);
    for (uint32_t y = 0; y < h; ++y) {
        for (uint32_t x = 0; x < w; ++x) {
            const size_t si = (static_cast<size_t>(y) * w + x) * 4;
            const size_t di = (static_cast<size_t>(y) * w + x) * 4;
            rgba[di + 0] = src[si + 2];  // R
            rgba[di + 1] = src[si + 1];  // G
            rgba[di + 2] = src[si + 0];  // B
            rgba[di + 3] = src[si + 3];  // A  (NX canvas is premultiplied-ish BGRA)
        }
    }
    return stbi_write_png(path.c_str(), w, h, 4, rgba.data(), w * 4) != 0;
}

// NX directories carry the ".img" suffix ("grassySoil.img"), while the map's
// bS/u/oS fields hold the bare name ("grassySoil"). Normalise here so callers
// never have to remember.
static std::string img_name(const std::string & bare) {
    if (bare.size() > 4 && bare.compare(bare.size() - 4, 4, ".img") == 0) return bare;
    return bare + ".img";
}

// Returns the PNG filename for a bitmap node, exporting it once.
static std::string export_bitmap(nl::node n, const std::string & key) {
    auto it = g_img_done.find(key);
    if (it != g_img_done.end()) return it->second;

    nl::bitmap bmp = n.get_bitmap();
    if (!bmp) { g_img_done[key] = ""; return ""; }

    std::string fname = key + ".png";
    for (char & c : fname) if (c == '/' || c == '\\' || c == ':') c = '_';
    fs::path dir = fs::path(g_outdir) / "img";
    fs::create_directories(dir);
    if (!write_png(bmp, (dir / fname).string())) { g_img_done[key] = ""; return ""; }
    ++g_img_written;
    g_img_done[key] = fname;
    return fname;
}

static std::string jget_str(nl::node n, const char * k, const std::string & def = "") {
    nl::node c = n[k];
    if (!c || c.data_type() != nl::node::type::string) return def;
    return c.get_string();
}
static int64_t jget_int(nl::node n, const char * k, int64_t def = 0) {
    nl::node c = n[k];
    if (!c) return def;
    // get_integer() on a string/bitmap node aborts inside NoLifeNx, so gate on
    // the type rather than trusting the caller.
    if (c.data_type() != nl::node::type::integer && c.data_type() != nl::node::type::real) return def;
    return c.get_integer();
}

// ---------------------------------------------------------------- 地图名缓存
// String/Map.img/<分类>/<mapid>/{mapName,streetName}。小地图标题栏和传送门
// tooltip 都要用（客户端 UIMiniMap::update_text 读的是同一份数据）。
struct MapName { std::string name, street; };
static std::map<std::string, MapName> g_map_names;
static bool g_map_names_loaded = false;

static void load_map_names() {
    if (g_map_names_loaded) return;
    g_map_names_loaded = true;
    if (!nl::nx::String) return;
    nl::node strMap = nl::nx::String["Map.img"];
    for (auto cat = strMap.begin(); cat != strMap.end(); ++cat) {
        nl::node c = *cat;
        for (auto mi = c.begin(); mi != c.end(); ++mi) {
            nl::node m = *mi;
            std::string id = m.name();
            if (id.size() > 4 && id.compare(id.size() - 4, 4, ".img") == 0)
                id = id.substr(0, id.size() - 4);
            MapName mn{jget_str(m, "mapName"), jget_str(m, "streetName")};
            g_map_names[id] = mn;
            // CN String keys drop the leading zeros ("1000000") while the map
            // imgs keep them ("000010000"). Register the numeric forms too so
            // either spelling resolves.
            std::string digits;
            for (char ch : id) {
                if (ch < '0' || ch > '9') { digits.clear(); break; }
                digits += ch;
            }
            if (!digits.empty()) {
                size_t nz = digits.find_first_not_of('0');
                std::string trim = (nz == std::string::npos) ? "0" : digits.substr(nz);
                g_map_names[trim] = mn;
                if (trim.size() < 9) g_map_names[std::string(9 - trim.size(), '0') + trim] = mn;
            }
        }
    }
}

static const MapName & map_name_of(const std::string & id) {
    static const MapName empty;
    load_map_names();
    auto it = g_map_names.find(id);
    return it == g_map_names.end() ? empty : it->second;
}

static std::string info_link(nl::node info) {
    nl::node link = info["link"];
    if (!link) return std::string();
    if (link.data_type() == nl::node::type::string) return link.get_string();
    if (link.data_type() == nl::node::type::integer)
        return std::to_string(link.get_integer());
    return std::string();
}

static std::string normalize_map_id(const std::string & raw) {
    for (char ch : raw) {
        if (ch < '0' || ch > '9') return std::string();
    }
    if (raw.empty()) return std::string();
    size_t nz = raw.find_first_not_of('0');
    std::string trim = (nz == std::string::npos) ? "0" : raw.substr(nz);
    if (trim.size() > 9) return std::string();
    return std::string(9 - trim.size(), '0') + trim;
}

static nl::node find_map_img(const std::string & id) {
    if (nl::nx::Map) {
        nl::node img = nl::nx::Map[(id + ".img").c_str()];
        if (img) return img;
        for (int shard = 0; shard < 10; ++shard) {
            std::string shardName = "Map" + std::to_string(shard);
            img = nl::nx::Map[shardName.c_str()][(id + ".img").c_str()];
            if (img) return img;
            img = nl::nx::Map["Map"][shardName.c_str()][(id + ".img").c_str()];
            if (img) return img;
        }
    }
    return nl::node();
}

// ---------------------------------------------------------------- life 全库导出
// 每张图的 life 节点就是官方刷怪表：怪物 id + 出生坐标 + 所站地面 + 重生时间。
// 反向聚合即可得到「怪物 → 出现地图」对照（boss 的 mobTime > 0 是重生秒数）。
static std::string csv_esc(const std::string & s) {
    if (s.find(',') == std::string::npos && s.find('"') == std::string::npos &&
        s.find('\n') == std::string::npos) return s;
    std::string out = "\"";
    for (char c : s) { out += c; if (c == '"') out += '"'; }
    return out + "\"";
}

static int cmd_life() {
    if (!load_cn()) return 2;
    // String/Map.img/<分类>/<mapid>/mapName —— 分类一层（elin、etc、Episode1GL…）
    std::map<std::string, std::string> map_names;
    if (nl::nx::String) {
        nl::node strMap = nl::nx::String["Map.img"];
        for (auto cat = strMap.begin(); cat != strMap.end(); ++cat) {
            for (auto mi = (*cat).begin(); mi != (*cat).end(); ++mi) {
                nl::node mn = (*mi)["mapName"];
                if (mn && mn.data_type() == nl::node::type::string)
                    map_names[(*mi).name()] = mn.get_string();
            }
        }
    }
    std::cout << "\xEF\xBB\xBF" << "mapid,mapname,type,id,x,y,fh,mobtime\n";
    int maps = 0, rows = 0;
    for_each_map_img([&](nl::node img) {
            std::string id = stem_of(img.name());
            nl::node lifeRoot = img["life"];
            if (!lifeRoot) return;
            ++maps;
            auto found = map_names.find(id);
            std::string mapname = (found != map_names.end()) ? found->second : std::string();
            for (auto li = lifeRoot.begin(); li != lifeRoot.end(); ++li) {
                nl::node l = *li;
                std::string type = jget_str(l, "type");
                if (type != "m" && type != "n") continue;  // 只关心怪和 NPC
                std::cout << csv_esc(id) << "," << csv_esc(mapname) << "," << type
                          << "," << csv_esc(jget_str(l, "id"))
                          << "," << jget_int(l, "x") << "," << jget_int(l, "y")
                          << "," << jget_int(l, "fh") << "," << jget_int(l, "mobTime")
                          << "\n";
                ++rows;
            }
    });
    std::cerr << "maps with life: " << maps << ", life rows: " << rows << "\n";
    return 0;
}

// ---------------------------------------------------------------- 小地图索引
// `nxmap mini-all <outdir>`：单进程遍历 Map/Map0..9 所有地图，把 miniMap/canvas
// 导成 <outdir>/<id>.png，并写 <outdir>/index.json（id → 坐标换算参数 + 地图名）。
// 只碰 miniMap 子树（NoLifeNx 按需解码），比整图导出快几个数量级 —— 给 Web 端
// 的「粘贴截图找地图」做模板匹配索引用。
static int cmd_mini_all(const std::string & outdir) {
    fs::create_directories(outdir);
    if (!load_cn()) return 2;
    std::ostringstream idx;
    idx << "{\n";
    bool first = true;
    int maps = 0, with_mm = 0;
    for_each_map_img([&](nl::node img) {
            std::string id = stem_of(img.name());
            ++maps;
            nl::node mm = img["miniMap"];
            nl::node canvas = mm ? mm["canvas"] : nl::node();
            nl::bitmap bmp = canvas ? canvas.get_bitmap() : nl::bitmap();
            if (!bmp) return;
            ++with_mm;
            if (!write_png(bmp, (fs::path(outdir) / (id + ".png")).string())) return;
            if (!first) idx << ",\n";
            first = false;
            const MapName & mn = map_name_of(id);
            idx << "  \"" << json_escape(id) << "\": {"
                << "\"cw\":" << bmp.width() << ",\"ch\":" << bmp.height()
                << ",\"centerX\":" << jget_int(mm, "centerX")
                << ",\"centerY\":" << jget_int(mm, "centerY")
                << ",\"mag\":" << jget_int(mm, "mag")
                << ",\"name\":\"" << json_escape(mn.name) << "\""
                << ",\"street\":\"" << json_escape(mn.street) << "\"}";
            // 进度必须落文件：Windows 下 stdout/stderr 接管道是全缓冲的，进度要等
            // 进程退出才吐出来（WebUI 进度条就会一直卡 0）。写个计数文件最可靠。
            if ((with_mm % 50) == 0) {
                std::ofstream pf(fs::path(outdir) / "_progress", std::ios::trunc);
                pf << with_mm;
            }
    });
    idx << "\n}\n";
    std::ofstream f(fs::path(outdir) / "index.json");
    f << idx.str();
    f.close();
    std::cerr << "\nmaps scanned: " << maps << ", minimap exported: " << with_mm << "\n";
    std::cout << "mini-all -> " << outdir << "  minimaps=" << with_mm << "\n";
    return 0;
}

// ---------------------------------------------------------------- 全库传送门表
// `nxmap portal-all <out.csv>`：单进程遍历所有地图，把 portal 节点导成 CSV
// （mapid,pn,pt,x,y,tm）。做小地图合成时要用 pt=2 的地面传送口坐标在画布上画圈，
// 逐图导出 map.json 太慢（1.4 万张），这里只碰 portal 子树，几十秒跑完。
static int cmd_portal_all(const std::string & outpath) {
    if (!load_cn()) return 2;
    std::ofstream f(outpath, std::ios::binary);
    if (!f) {
        std::cerr << "cannot write: " << outpath << "\n";
        return 2;
    }
    f << "\xEF\xBB\xBF" << "mapid,pn,pt,x,y,tm\n";
    int maps = 0, rows = 0;
    for_each_map_img([&](nl::node img) {
            std::string id = stem_of(img.name());
            nl::node pr = img["portal"];
            if (!pr) return;
            ++maps;
            for (auto it = pr.begin(); it != pr.end(); ++it) {
                nl::node p = *it;
                f << csv_esc(id) << "," << csv_esc(jget_str(p, "pn")) << ","
                  << jget_int(p, "pt") << "," << jget_int(p, "x") << ","
                  << jget_int(p, "y") << "," << jget_int(p, "tm") << "\n";
                ++rows;
            }
            if ((maps % 200) == 0) {
                std::fprintf(stderr, "maps: %d\r", maps);
                std::fflush(stderr);
            }
    });
    f.close();
    std::cerr << "\nmaps with portal: " << maps << ", portal rows: " << rows << "\n";
    std::cout << "portal-all -> " << outpath << "  rows=" << rows << "\n";
    return 0;
}

// ---------------------------------------------------------------- 全库地图信息
// `nxmap info-all <out.csv>`：单进程遍历所有地图，只读 info 里的地图等级限制。
// 怪物数值在国服服务端才有；现代库没有整只怪等级时，lvLimit 是最可靠的
// 地图等级兜底（客户端进图/推荐范围用它，不是怪物等级）。
static int cmd_info_all(const std::string & outpath) {
    if (!load_cn()) return 2;
    std::ofstream f(outpath, std::ios::binary);
    if (!f) {
        std::cerr << "cannot write: " << outpath << "\n";
        return 2;
    }
    f << "\xEF\xBB\xBF" << "mapid,name,street,lvLimit,link\n";
    int maps = 0, with_lv = 0, with_link = 0;
    for_each_map_img([&](nl::node img) {
            std::string id = stem_of(img.name());
            const MapName & nm = map_name_of(id);
            std::string link = info_link(img["info"]);
            std::string name = nm.name, street = nm.street;
            if (!link.empty()) ++with_link;
            if ((name.empty() || street.empty()) && !link.empty()) {
                std::set<std::string> seen;
                seen.insert(id);
                std::string next = normalize_map_id(link);
                for (int hops = 0; hops < 8 && !next.empty() &&
                        seen.find(next) == seen.end(); ++hops) {
                    seen.insert(next);
                    nl::node target = find_map_img(next);
                    if (!target) break;
                    const MapName & tn = map_name_of(next);
                    if (name.empty()) name = tn.name;
                    if (street.empty()) street = tn.street;
                    if (!name.empty() && !street.empty()) break;
                    next = normalize_map_id(info_link(target["info"]));
                }
            }
            int64_t lv = jget_int(img["info"], "lvLimit");
            if (lv > 0) ++with_lv;
            f << csv_esc(id) << "," << csv_esc(name) << ","
              << csv_esc(street) << "," << lv << "," << csv_esc(link) << "\n";
            ++maps;
            if ((maps % 200) == 0) {
                std::fprintf(stderr, "maps: %d\r", maps);
                std::fflush(stderr);
            }
    });
    f.close();
    std::cerr << "\nmaps scanned: " << maps << ", with lvLimit: " << with_lv
              << ", with link: " << with_link << "\n";
    std::cout << "info-all -> " << outpath << "  maps=" << maps << "\n";
    return 0;
}

int main(int argc, char ** argv) {
    if (argc >= 2 && std::strcmp(argv[1], "life") == 0)
        return cmd_life();
    if (argc >= 3 && std::strcmp(argv[1], "mini-all") == 0)
        return cmd_mini_all(argv[2]);
    if (argc >= 3 && std::strcmp(argv[1], "portal-all") == 0)
        return cmd_portal_all(argv[2]);
    if (argc >= 3 && std::strcmp(argv[1], "info-all") == 0)
        return cmd_info_all(argv[2]);
    if (argc < 3) {
        std::cerr << "usage:\n"
                     "  nxmap <mapid> <outdir>\n"
                     "  nxmap life        # 全库刷怪表 CSV（mapid,mapname,type,id,x,y,fh,mobtime）\n"
                     "  nxmap mini-all <outdir>  # 全库小地图索引（<id>.png + index.json）\n"
                     "  nxmap portal-all <out.csv>  # 全库传送门表（mapid,pn,pt,x,y,tm）\n"
                     "  nxmap info-all <out.csv>   # 全库地图信息表（mapid,name,street,lvLimit,link）\n";
        return 1;
    }
    const std::string mapid = argv[1];
    g_outdir = argv[2];
    fs::create_directories(g_outdir);

    if (!load_cn()) return 2;

    // Map id lookup, accepting every layout we produce:
    //   full CN merge : Map/Map/Map{N}/<id>.img is the outlink service tree -
    //                   the real shards sit at Map/Map{N}/<id>.img (Map1..9)
    //                   with Map0's ids flat at Map/<id>.img;
    //   single shard  : Map/<id>.img;
    //   v83 classic   : Map/Map/Map{N}/<id>.img.
    nl::node img = nl::nx::Map[(mapid + ".img").c_str()];
    for (const char * shard : {"Map0","Map1","Map2","Map3","Map4","Map5","Map6","Map7","Map8","Map9"}) {
        if (img) break;
        img = nl::nx::Map[shard][(mapid + ".img").c_str()];
        if (!img) img = nl::nx::Map["Map"][shard][(mapid + ".img").c_str()];
    }
    if (!img) { std::cerr << "map " << mapid << " not found\n"; return 2; }

    std::ostringstream meta;
    meta << "{\n";
    // id 必须写成字符串：有些地图 id 带前导零（000000001、001000005…），
    // 直接当数字输出就是 000000001 → 非法 JSON，整个 map.json 解析失败。
    meta << "  \"id\": \"" << json_escape(mapid) << "\",\n";
    const MapName & mn = map_name_of(mapid);
    meta << "  \"name\": \"" << json_escape(mn.name) << "\",\n";
    meta << "  \"streetName\": \"" << json_escape(mn.street) << "\",\n";
    meta << "  \"cacheV\": 2,\n";

    nl::node info = img["info"];
    meta << "  \"info\": {";
    if (info) {
        bool first = true;
        for (auto it = info.begin(); it != info.end(); ++it) {
            nl::node c = *it;
            if (!first) meta << ",";
            first = false;
            meta << "\n    \"" << json_escape(c.name()) << "\": ";
            switch (c.data_type()) {
            case nl::node::type::integer: meta << c.get_integer(); break;
            case nl::node::type::real:    meta << c.get_real(); break;
            case nl::node::type::string:  meta << "\"" << json_escape(c.get_string()) << "\""; break;
            default: meta << "null"; break;
            }
        }
        meta << "\n  ";
    }
    meta << "},\n";

    // ---- backgrounds ----
    meta << "  \"back\": [";
    {
        bool first = true;
        nl::node back = img["back"];
        for (int slot = 0; ; ++slot) {
            std::string slot_name = std::to_string(slot);
            nl::node b = back[slot_name.c_str()];
            if (!b || b.size() == 0) break;
            std::string bs = jget_str(b, "bS");
            int no = static_cast<int>(jget_int(b, "no", 0));
            const bool animated = jget_int(b, "ani", 0) != 0;
            std::string key;
            nl::node bmpnode;
            if (animated) {
                key = "Back/" + bs + "/ani/" + std::to_string(no) + "/ani0";
                nl::node ani = nl::nx::Map["Back"][img_name(bs).c_str()]
                                     ["ani"][std::to_string(no).c_str()];
                bmpnode = ani["0"];
                if (!bmpnode && ani)
                    for (nl::node ch : ani) { bmpnode = ch; break; }
            } else {
                key = "Back/" + bs + "/back/" + std::to_string(no);
                bmpnode = nl::nx::Map["Back"][img_name(bs).c_str()]
                                ["back"][std::to_string(no).c_str()];
            }
            std::string png = bmpnode ? export_bitmap(bmpnode, key) : "";
            nl::node origin = bmpnode ? bmpnode["origin"] : nl::node();
            int ox = origin ? origin.x() : 0;
            int oy = origin ? origin.y() : 0;
            if (!first) meta << ",";
            first = false;
            meta << "\n    {\"bS\":\"" << json_escape(bs) << "\",\"no\":" << no
                 << ",\"slot\":" << slot
                 << ",\"x\":" << jget_int(b, "x") << ",\"y\":" << jget_int(b, "y")
                 << ",\"rx\":" << jget_int(b, "rx") << ",\"ry\":" << jget_int(b, "ry")
                 << ",\"type\":" << jget_int(b, "type") << ",\"a\":" << jget_int(b, "a", 255)
                 << ",\"front\":" << jget_int(b, "front") << ",\"ani\":" << jget_int(b, "ani")
                 << ",\"f\":" << jget_int(b, "f") << ",\"cx\":" << jget_int(b, "cx")
                 << ",\"cy\":" << jget_int(b, "cy")
                 << ",\"ox\":" << ox << ",\"oy\":" << oy
                 << ",\"img\":\"" << json_escape(png) << "\"}";
        }
        meta << "\n  ],\n";
    }

    // ---- layers: tile + obj, each with its own z ordering ----
    meta << "  \"layers\": [";
    for (int li = 0; li < 8; ++li) {
        nl::node layer = img[std::to_string(li).c_str()];
        if (li) meta << ",";
        meta << "\n    {\"index\":" << li << ",\"tile\":[";
        bool firstT = true;
        // Bind the sub-node to a named local first. Calling begin()/end() on two
        // separate temporaries from operator[] yields dangling iterators.
        nl::node tileRoot = layer["tile"];
        for (auto it = tileRoot.begin(); it != tileRoot.end(); ++it) {
            nl::node t = *it;
            std::string u = jget_str(t, "u");
            int no = static_cast<int>(jget_int(t, "no", 0));
            std::string key = "Tile/" + u + "/" + std::to_string(no);
            // Tile layout: Tile/<tS>.img/<u>/<no>: the set name is layer info/tS; — u (edU, enH0, ...) is a
            // subfolder inside the tile-set image, NOT an image itself.
            std::string ts = jget_str(layer["info"], "tS");
            nl::node bmpnode = nl::nx::Map["Tile"][img_name(ts).c_str()][u.c_str()][std::to_string(no).c_str()];
            std::string png = bmpnode ? export_bitmap(bmpnode, key) : "";
            nl::node origin = bmpnode["origin"];
            int ox = origin ? origin.x() : 0;
            int oy = origin ? origin.y() : 0;
            if (!firstT) meta << ",";
            firstT = false;
            meta << "\n      {\"u\":\"" << json_escape(u) << "\",\"no\":" << no
                 << ",\"x\":" << jget_int(t, "x") << ",\"y\":" << jget_int(t, "y")
                 << ",\"z\":" << jget_int(t, "zM", jget_int(t, "z"))
                 << ",\"ox\":" << ox << ",\"oy\":" << oy
                 << ",\"img\":\"" << json_escape(png) << "\"}";
        }
        meta << "\n    ],\"obj\":[";
        bool firstO = true;
        nl::node objRoot = layer["obj"];
        for (auto it = objRoot.begin(); it != objRoot.end(); ++it) {
            nl::node o = *it;
            std::string os = jget_str(o, "oS");
            std::string l0 = jget_str(o, "l0");
            std::string l1 = jget_str(o, "l1");
            std::string l2 = jget_str(o, "l2");
            // CN clients dropped "no": the object variant moved into l2, and the
            // frame index lives in "f". Classic maps still carry "no".
            nl::node noNode = o["no"];
            const bool has_no = noNode && noNode.data_type() == nl::node::type::integer;
            int no = has_no ? static_cast<int>(noNode.get_integer()) : 0;
            // "f" is the horizontal flip flag in v83 maps, not a frame index.
            const int frame = 0;
            std::string key = "Obj/" + os + "/" + l0 + "/" + l1 + "/" + l2;
            if (has_no) key += "/" + std::to_string(no);
            // l2 is empty for many objects; indexing with "" lands on nothing.
            nl::node objNode = nl::nx::Map["Obj"][img_name(os).c_str()][l0.c_str()][l1.c_str()];
            if (!l2.empty()) objNode = objNode[l2.c_str()];
            if (has_no && objNode) objNode = objNode[std::to_string(no).c_str()];
            nl::node bmpnode = objNode;
            if (bmpnode && bmpnode.data_type() != nl::node::type::bitmap) {
                nl::node fr = bmpnode[std::to_string(frame).c_str()];
                if (fr) bmpnode = fr;
            }
            std::string png = bmpnode ? export_bitmap(bmpnode, key + "/" + std::to_string(frame)) : "";
            if (png.empty()) {
                // Animated objs store frames under ani/0..N; use frame 0
                // (帧号不一定从 0 开始：不行就取第一个子节点).
                nl::node a0 = objNode["ani"]["0"];
                if (!a0)
                    for (nl::node ch : objNode["ani"]) { a0 = ch; break; }
                if (a0) png = export_bitmap(a0, key + "/ani0");
            }
            nl::node origin = bmpnode["origin"];
            if (!origin) origin = objNode["origin"];
            int ox = origin ? origin.x() : 0;
            int oy = origin ? origin.y() : 0;
            if (!firstO) meta << ",";
            firstO = false;
            meta << "\n      {\"oS\":\"" << json_escape(os) << "\",\"l0\":\"" << json_escape(l0)
                 << "\",\"l1\":\"" << json_escape(l1) << "\",\"l2\":\"" << json_escape(l2)
                 << "\",\"no\":" << no
                 << ",\"x\":" << jget_int(o, "x") << ",\"y\":" << jget_int(o, "y")
                 << ",\"z\":" << jget_int(o, "z", jget_int(o, "zM"))
                 << ",\"f\":" << jget_int(o, "f")
                 << ",\"ox\":" << ox << ",\"oy\":" << oy
                 << ",\"img\":\"" << json_escape(png) << "\"}";
        }
        meta << "\n    ]}";
    }
    meta << "\n  ],\n";

    // ---- footholds (walkable ground segments) ----
    meta << "  \"foothold\": [";
    {
        bool first = true;
        nl::node fh = img["foothold"];
        // Note the three levels: foothold/<layer>/<group>/<seg>. Level 2 is a
        // grouping bucket, not a segment, so a two-level walk reads the wrong
        // node and then indexes into garbage. The layer is the bucket name
        // (level 1), segments have no "layer" child of their own.
        for (auto a = fh.begin(); a != fh.end(); ++a) {
            int layer = atoi(a.name().c_str());
            std::cerr << "[fh] bucket '" << a.name() << "' -> layer " << layer << std::endl;
            nl::node lvl = *a;
            for (auto b = lvl.begin(); b != lvl.end(); ++b) {
                nl::node segs = *b;
                for (auto c = segs.begin(); c != segs.end(); ++c) {
                    nl::node seg = *c;
                    if (!first) meta << ",";
                    first = false;
                    meta << "\n    {\"id\":" << atoi(c.name().c_str())
                         << ",\"x1\":" << jget_int(seg, "x1") << ",\"y1\":" << jget_int(seg, "y1")
                         << ",\"x2\":" << jget_int(seg, "x2") << ",\"y2\":" << jget_int(seg, "y2")
                         << ",\"prev\":" << jget_int(seg, "prev") << ",\"next\":" << jget_int(seg, "next")
                         << ",\"layer\":" << layer << "}";
                }
            }
        }
        meta << "\n  ],\n";
    }

    // ---- ladders / ropes (MapInfo::ladders, Ladder::Ladder) ----
    // l = true 表示梯子（ladder），false 是绳子（rope）；决定攀爬姿势用哪个 stance。
    meta << "  \"ladderRope\": [";
    {
        bool first = true;
        for (auto lr : img["ladderRope"]) {
            if (!first) meta << ",";
            first = false;
            meta << "\n    {\"x\":" << jget_int(lr, "x") << ",\"y1\":" << jget_int(lr, "y1")
                 << ",\"y2\":" << jget_int(lr, "y2") << ",\"l\":" << (lr["l"].get_bool() ? 1 : 0) << "}";
        }
        meta << "\n  ],\n";
    }

    // ---- portals ----
    meta << "  \"portal\": [";
    {
        bool first = true;
        nl::node portalRoot = img["portal"];
        for (auto it = portalRoot.begin(); it != portalRoot.end(); ++it) {
            nl::node p = *it;
            if (!first) meta << ",";
            first = false;
            // tm 是目标地图 id：客户端在小地图上悬停传送门时显示它的 mapName，
            // 这里直接把名字查好，前端就不用再问一次 String.nx。
            const int64_t tm = jget_int(p, "tm");
            std::string tmn;
            if (tm > 0) {
                char buf[16];
                std::snprintf(buf, sizeof(buf), "%09lld", static_cast<long long>(tm));
                tmn = map_name_of(buf).name;
            }
            meta << "\n    {\"pn\":\"" << json_escape(jget_str(p, "pn")) << "\",\"pt\":" << jget_int(p, "pt")
                 << ",\"x\":" << jget_int(p, "x") << ",\"y\":" << jget_int(p, "y")
                 << ",\"tm\":" << tm << ",\"tn\":\"" << json_escape(jget_str(p, "tn")) << "\""
                 << ",\"tmn\":\"" << json_escape(tmn) << "\""
                 << ",\"index\":" << json_escape(p.name()) << "}";
        }
        meta << "\n  ],\n";
    }

    // ---- miniMap（客户端 UIMiniMap 用的那份预烘焙小图 + 坐标换算参数） ----
    // canvas 是 WZ 里已经缩好的小图；真实地图坐标 p 映射到画布像素的规则是
    //   px = (p.x + centerX) / 2^mag,  py = (p.y + centerY) / 2^mag
    // 与 UIMiniMap::draw_movable_markers / update_static_markers 完全一致。
    meta << "  \"miniMap\": ";
    {
        nl::node mm = img["miniMap"];
        // 不是所有图都有 miniMap（hideMinimap / 部分副本图），先判空再取下标，
        // 否则 NoLifeNx 会在无效节点上 abort。
        nl::node canvas = mm ? mm["canvas"] : nl::node();
        std::string png = canvas ? export_bitmap(canvas, "minimap") : "";
        if (!mm || png.empty()) {
            meta << "null";
        } else {
            nl::bitmap bmp = canvas.get_bitmap();
            int64_t w = jget_int(mm, "width");
            int64_t h = jget_int(mm, "height");
            if (w <= 0) w = bmp ? bmp.width() : 0;
            if (h <= 0) h = bmp ? bmp.height() : 0;
            meta << "{\"img\":\"" << json_escape(png) << "\""
                 << ",\"w\":" << w << ",\"h\":" << h
                 << ",\"cw\":" << (bmp ? bmp.width() : 0)
                 << ",\"ch\":" << (bmp ? bmp.height() : 0)
                 << ",\"centerX\":" << jget_int(mm, "centerX")
                 << ",\"centerY\":" << jget_int(mm, "centerY")
                 << ",\"mag\":" << jget_int(mm, "mag") << "}";
        }
    }
    meta << ",\n";

    // ---- life (npcs/mobs placed on the map) ----
    meta << "  \"life\": [";
    {
        bool first = true;
        nl::node lifeRoot = img["life"];
        for (auto it = lifeRoot.begin(); it != lifeRoot.end(); ++it) {
            nl::node l = *it;
            if (!first) meta << ",";
            first = false;
            meta << "\n    {\"type\":\"" << json_escape(jget_str(l, "type")) << "\""
                 << ",\"id\":\"" << json_escape(jget_str(l, "id")) << "\""
                 << ",\"x\":" << jget_int(l, "x") << ",\"y\":" << jget_int(l, "y")
                 << ",\"cy\":" << jget_int(l, "cy") << ",\"fh\":" << jget_int(l, "fh")
                 << ",\"rx0\":" << jget_int(l, "rx0") << ",\"rx1\":" << jget_int(l, "rx1")
                 << ",\"mobTime\":" << jget_int(l, "mobTime") << "}";
        }
        meta << "\n  ]\n";
    }
    meta << "}\n";

    std::ofstream f(fs::path(g_outdir) / "map.json");
    f << meta.str();
    f.close();

    std::cout << "map " << mapid << " -> " << g_outdir
              << "  bitmaps=" << g_img_written
              << "  json=" << meta.str().size() << "B\n";
    return 0;
}
