// nxpet: export pet sprites from the CN client's Item/Pet NX.
//
//   nxpet count                         -- pets / animations / frames summary
//   nxpet list                          -- csv: id,name,anims,frames
//   nxpet export <outdir> [options]     -- one PNG per animation frame
//
// Options:
//   --only <id>        one pet only
//   --icons-only       export info/icon* only
//   --no-icons         skip info/icon* (default: included)
//   --stand-only       only stand/stand0/stand1/stand2 animations
//   --first-frame      one frame per animation
//   --flat             no per-pet subfolders
//   --named            folder name "<id>_<name>"
//
// Must run from the directory that holds Pet.nx / String.nx.
#define STB_IMAGE_WRITE_IMPLEMENTATION
#include <stb/stb_image_write.h>

#include <nlnx/nx.hpp>
#include <nlnx/node.hpp>
#include <nlnx/bitmap.hpp>
#include <lz4.h>

#include <algorithm>
#include <cctype>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <set>
#include <string>
#include <vector>

namespace fs = std::filesystem;

// nlnx load_all() assumes a classic full NX set; the CN layout ships
// self-contained files. Open exactly what we need by name.
namespace nl { namespace nx { node add_file(std::string name); } }

static nl::node g_pet, g_canvas, g_str;

static bool collect_roots() {
    nl::node f = nl::nx::add_file("Pet.nx");
    if (!f) return false;
    g_pet = f["Pet"] ? f["Pet"] : f;
    g_canvas = g_pet["_Canvas"];
    nl::node s = nl::nx::add_file("String.nx");
    if (s) g_str = s["String"] ? s["String"] : s;
    return true;
}

static bool is_uint(const std::string & s) {
    if (s.empty()) return false;
    for (char c : s) if (!std::isdigit(static_cast<unsigned char>(c))) return false;
    return true;
}

static std::vector<std::string> list_ids() {
    std::set<std::string> ids;
    for (nl::node c : g_pet) {
        std::string n = c.name();
        if (n.size() < 5 || n.compare(n.size() - 4, 4, ".img") != 0) continue;
        std::string id = n.substr(0, n.size() - 4);
        if (is_uint(id)) ids.insert(id);
    }
    return std::vector<std::string>(ids.begin(), ids.end());
}

static nl::node find_img(const std::string & id) {
    return g_pet[(id + ".img").c_str()];
}

static std::string pet_name(const std::string & id) {
    if (!g_str) return std::string();
    nl::node n = g_str["Pet.img"][id.c_str()]["name"];
    if (!n || n.data_type() != nl::node::type::string) return std::string();
    return n.get_string();
}

static std::string bmp_dim(nl::node n) {
    if (!n || n.data_type() != nl::node::type::bitmap) return std::string();
    nl::bitmap b = n.get_bitmap();
    if (!b) return std::string();
    return std::to_string(b.width()) + "x" + std::to_string(b.height());
}

// Root frames are 1x1 placeholders whose _outlink points at the real bitmap:
//   Item/Pet/_Canvas/<id>.img/<anim>/<frame>
static nl::node resolve_outlink(nl::node n) {
    if (!n) return nl::node();
    nl::node o = n["_outlink"];
    if (!o || o.data_type() != nl::node::type::string) return nl::node();
    std::string s = o.get_string();
    const std::string mark = "_Canvas/";
    size_t p = s.find(mark);
    if (p == std::string::npos || !g_canvas) return nl::node();
    std::string rel = s.substr(p + mark.size());
    nl::node cur = g_canvas;
    size_t start = 0;
    while (start < rel.size()) {
        size_t slash = rel.find('/', start);
        std::string seg = rel.substr(start, slash == std::string::npos ? std::string::npos : slash - start);
        if (!seg.empty()) cur = cur[seg.c_str()];
        if (!cur) return nl::node();
        if (slash == std::string::npos) break;
        start = slash + 1;
    }
    return cur;
}

struct Src {
    int w = 0, h = 0, ox = 0, oy = 0;
    std::vector<unsigned char> own;
    const unsigned char * pixels() const { return own.data(); }
};

static bool decode(nl::node bmpNode, nl::node originNode, Src & s) {
    if (!bmpNode || bmpNode.data_type() != nl::node::type::bitmap) return false;
    nl::bitmap b = bmpNode.get_bitmap();
    if (!b) return false;
    s.w = static_cast<int>(b.width());
    s.h = static_cast<int>(b.height());
    if (s.w <= 0 || s.h <= 0 || s.w > 8192 || s.h > 8192) return false;
    const char * comp = reinterpret_cast<const char *>(b.id());
    if (!comp) return false;
    uint32_t compLen = 0;
    std::memcpy(&compLen, comp, sizeof(compLen));
    if (compLen == 0 || compLen > (64u << 20)) return false;
    size_t outLen = static_cast<size_t>(s.w) * s.h * 4;
    s.own.resize(outLen);
    int r = LZ4_decompress_safe(comp + 4, reinterpret_cast<char *>(s.own.data()),
                                static_cast<int>(compLen), static_cast<int>(outLen));
    if (r < 0) return false;
    nl::node o = originNode["origin"];
    if (!o || o.data_type() != nl::node::type::vector) o = bmpNode["origin"];
    if (o && o.data_type() == nl::node::type::vector) {
        s.ox = o.x(); s.oy = o.y();
    }
    return true;
}

static bool real_bitmap(nl::node n) {
    std::string d = bmp_dim(n);
    if (d.empty()) return false;
    return d != "1x1";
}

// Returns (bitmap node, origin node) pairs for one logical frame.
static void frame_sources(nl::node fr, std::vector<std::pair<nl::node, nl::node>> & out) {
    if (!fr) return;
    for (nl::node ch : fr) {
        if (ch.data_type() != nl::node::type::bitmap) continue;
        nl::node src = resolve_outlink(ch);
        if (!src || !real_bitmap(src)) src = ch;
        if (real_bitmap(src)) out.push_back({src, ch});
    }
    if (!out.empty()) return;
    nl::node src = resolve_outlink(fr);
    if (!src || !real_bitmap(src)) src = fr;
    if (real_bitmap(src)) out.push_back({src, fr});
}

static bool compose(const std::vector<Src> & srcs, std::vector<unsigned char> & canvas,
                    int & W, int & H, int & ax, int & ay) {
    if (srcs.empty()) return false;
    int minx = INT_MAX, miny = INT_MAX, maxx = INT_MIN, maxy = INT_MIN;
    for (const Src & s : srcs) {
        int lx = -s.ox, ly = -s.oy;
        minx = std::min(minx, lx); miny = std::min(miny, ly);
        maxx = std::max(maxx, lx + s.w); maxy = std::max(maxy, ly + s.h);
    }
    W = maxx - minx; H = maxy - miny;
    if (W <= 0 || H <= 0 || W > 8192 || H > 8192) return false;
    ax = -minx; ay = -miny;
    canvas.assign(static_cast<size_t>(W) * H * 4, 0);
    for (const Src & s : srcs) {
        int lx = -s.ox - minx, ly = -s.oy - miny;
        for (int r = 0; r < s.h; ++r) {
            int dy = ly + r;
            if (dy < 0 || dy >= H) continue;
            for (int c = 0; c < s.w; ++c) {
                int dx = lx + c;
                if (dx < 0 || dx >= W) continue;
                const unsigned char * p = s.pixels() + (static_cast<size_t>(r) * s.w + c) * 4;
                unsigned char sa = p[3];
                if (!sa) continue;
                unsigned char * d = canvas.data() + (static_cast<size_t>(dy) * W + dx) * 4;
                if (sa == 255) {
                    d[0] = p[2]; d[1] = p[1]; d[2] = p[0]; d[3] = 255;
                } else {
                    int ia = sa, inv = 255 - ia;
                    d[0] = static_cast<unsigned char>((p[2] * ia + d[0] * inv) / 255);
                    d[1] = static_cast<unsigned char>((p[1] * ia + d[1] * inv) / 255);
                    d[2] = static_cast<unsigned char>((p[0] * ia + d[0] * inv) / 255);
                    d[3] = static_cast<unsigned char>(ia + (d[3] * inv) / 255);
                }
            }
        }
    }
    return true;
}

static std::string safe_name(const std::string & s) {
    std::string out;
    for (unsigned char c : s) {
        if (c < 0x20 || c == '/' || c == '\\' || c == ':' || c == '*' || c == '?' ||
            c == '"' || c == '<' || c == '>' || c == '|') out += '_';
        else out += static_cast<char>(c);
    }
    while (!out.empty() && (out.back() == ' ' || out.back() == '.')) out.pop_back();
    return out;
}

#ifdef _WIN32
#include <windows.h>
static fs::path u8path(const std::string & s) {
    if (s.empty()) return fs::path();
    int w = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, nullptr, 0);
    std::wstring ws(static_cast<size_t>(w > 0 ? w - 1 : 0), L'\0');
    if (w > 1) MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, ws.data(), w);
    return fs::path(ws);
}
#else
static fs::path u8path(const std::string & s) { return fs::path(s); }
#endif

static std::vector<std::string> frame_names(nl::node anim, bool names_ok) {
    std::vector<std::string> out;
    for (nl::node ch : anim) {
        std::string n = ch.name();
        if (is_uint(n)) out.push_back(n);
        else if (names_ok && n.rfind("icon", 0) == 0) out.push_back(n);
    }
    std::sort(out.begin(), out.end(), [](const std::string & a, const std::string & b) {
        if (is_uint(a) && is_uint(b)) return std::atoi(a.c_str()) < std::atoi(b.c_str());
        return a < b;
    });
    return out;
}

static long long pet_frames(nl::node img) {
    long long n = 0;
    for (nl::node anim : img) {
        std::string a = anim.name();
        if (a == "info") continue;
        n += static_cast<long long>(frame_names(anim, false).size());
    }
    nl::node info = img["info"];
    if (info) n += static_cast<long long>(frame_names(info, true).size());
    return n;
}

static int cmd_count() {
    long long anims = 0, frames = 0, withbits = 0;
    for (const std::string & id : list_ids()) {
        nl::node img = find_img(id);
        if (!img) continue;
        bool any = false;
        for (nl::node anim : img) {
            if (anim.name() == "info") continue;
            ++anims;
            frames += static_cast<long long>(frame_names(anim, false).size());
            any = true;
        }
        if (any) ++withbits;
    }
    std::cout << "pets=" << list_ids().size() << " anims=" << anims
              << " frames=" << frames << " with_anims=" << withbits << "\n";
    return 0;
}

static int cmd_list() {
    std::cout << "id,name,anims,frames\n";
    for (const std::string & id : list_ids()) {
        nl::node img = find_img(id);
        if (!img) continue;
        long long an = 0;
        for (nl::node a : img) if (a.name() != "info") ++an;
        std::string nm = pet_name(id);
        std::cout << id << ",\"" << nm << "\"," << an << ","
                  << pet_frames(img) << "\n";
    }
    return 0;
}

struct Opts {
    std::string only;
    bool flat = false, named = false, icons_only = false, no_icons = false;
    bool stand_only = false, first_frame = false;
};

static bool is_stand(const std::string & a) {
    return a == "stand" || a == "stand0" || a == "stand1" || a == "stand2";
}

static int cmd_export(const std::string & outdir, const Opts & opt) {
    std::vector<std::string> ids = list_ids();
    if (!opt.only.empty()) ids = { opt.only };
    fs::create_directories(outdir);
    std::ofstream man(fs::path(outdir) / "manifest.csv", std::ios::binary);
    man << "\xEF\xBB\xBF" << "id,name,anim,frame,file,w,h,ox,oy,delay\n";

    long long written = 0, pets_done = 0, pets_skip = 0, lastMark = -1;
    for (const std::string & id : ids) {
        nl::node img = find_img(id);
        if (!img) { ++pets_skip; continue; }
        std::string name = pet_name(id);
        std::string dirname = opt.named && !name.empty()
            ? (id + "_" + safe_name(name)) : id;
        fs::path dir = opt.flat ? fs::path(outdir) : fs::path(outdir) / u8path(dirname);
        bool dirReady = opt.flat;
        long long petWritten = 0;

        for (nl::node anim : img) {
            std::string an = anim.name();
            bool icons = (an == "info");
            if (icons && opt.no_icons) continue;
            if (!icons && opt.icons_only) continue;
            if (!icons && opt.stand_only && !is_stand(an)) continue;
            for (const std::string & fn : frame_names(anim, icons)) {
                nl::node fr = anim[fn.c_str()];
                if (!fr) continue;
                std::vector<std::pair<nl::node, nl::node>> refs;
                frame_sources(fr, refs);
                std::vector<Src> srcs;
                for (const auto & ref : refs) {
                    Src s;
                    if (decode(ref.first, ref.second, s)) {
                        srcs.push_back(s);
                    }
                }
                if (srcs.empty()) continue;
                std::vector<unsigned char> canvas;
                int W = 0, H = 0, ax = 0, ay = 0;
                if (!compose(srcs, canvas, W, H, ax, ay)) continue;
                if (!dirReady) {
                    std::error_code ec;
                    fs::create_directories(dir, ec);
                    dirReady = true;
                }
                int delay = 0;
                nl::node dl = fr["delay"];
                if (!dl || dl.data_type() != nl::node::type::integer) {
                    for (nl::node ch : fr) {
                        nl::node d2 = ch["delay"];
                        if (d2 && d2.data_type() == nl::node::type::integer) {
                            dl = d2; break;
                        }
                    }
                }
                if (dl && dl.data_type() == nl::node::type::integer)
                    delay = static_cast<int>(dl.get_integer());
                std::string base = opt.flat ? (dirname + "_" + an + "_" + fn) : (an + "_" + fn);
                fs::path out = dir / (base + ".png");
                int png_size = 0;
                unsigned char * png = stbi_write_png_to_mem(canvas.data(), W * 4, W, H, 4, &png_size);
                bool wrote = false;
                if (png && png_size > 0) {
                    std::ofstream f(out, std::ios::binary);
                    if (f) {
                        f.write(reinterpret_cast<const char *>(png), png_size);
                        wrote = static_cast<bool>(f);
                    }
                    STBIW_FREE(png);
                }
                if (!wrote) continue;
                man << id << ",\"" << name << "\"," << an << "," << fn << ",\""
                    << out.filename().string() << "\"," << W << "," << H << ","
                    << ax << "," << ay << "," << delay << "\n";
                ++written; ++petWritten;
                if (written / 500 != lastMark) {
                    lastMark = written / 500;
                    std::printf("progress: %lld png, pet %s\n", written, id.c_str());
                    std::fflush(stdout);
                }
                if (opt.first_frame) break;
            }
        }
        if (petWritten) ++pets_done; else ++pets_skip;
        std::printf("pet %s ok (%lld png, total %lld)\n", id.c_str(), petWritten, written);
        std::fflush(stdout);
    }
    man.close();
    std::cout << "pets_exported=" << pets_done << " pets_skipped=" << pets_skip
              << " png=" << written << "\noutdir=" << outdir << "\n";
    return 0;
}

int main(int argc, char ** argv) {
    if (argc < 2) {
        std::cerr << "usage:\n"
                     "  nxpet count\n"
                     "  nxpet list\n"
                     "  nxpet export <outdir> [--only <id>] [--icons-only] [--no-icons]\n"
                     "                       [--stand-only] [--first-frame] [--flat] [--named]\n";
        return 1;
    }
    if (!collect_roots()) { std::cerr << "Pet.nx not found in cwd\n"; return 2; }
    std::string cmd = argv[1];
    if (cmd == "count") return cmd_count();
    if (cmd == "list") return cmd_list();
    if (cmd == "export") {
        if (argc < 3) { std::cerr << "missing outdir\n"; return 1; }
        Opts o;
        for (int i = 3; i < argc; ++i) {
            std::string a = argv[i];
            if (a == "--icons-only") o.icons_only = true;
            else if (a == "--no-icons") o.no_icons = true;
            else if (a == "--stand-only") o.stand_only = true;
            else if (a == "--first-frame") o.first_frame = true;
            else if (a == "--flat") o.flat = true;
            else if (a == "--named") o.named = true;
            else if (a == "--only" && i + 1 < argc) o.only = argv[++i];
            else { std::cerr << "unknown option " << a << "\n"; return 1; }
        }
        return cmd_export(argv[2], o);
    }
    std::cerr << "unknown command " << cmd << "\n";
    return 1;
}
