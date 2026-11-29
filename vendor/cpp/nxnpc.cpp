// nxnpc: export one NPC's animation frames out of Npc.nx.
//
//   nxnpc export <outdir> --only <id>

#define STB_IMAGE_WRITE_IMPLEMENTATION
#include <stb/stb_image_write.h>

#include <nlnx/nx.hpp>
#include <nlnx/node.hpp>
#include <nlnx/bitmap.hpp>
#include <lz4.h>

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <algorithm>
#include <cctype>
#include <climits>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

namespace fs = std::filesystem;

namespace nl { namespace nx { node add_file(std::string name); } }

static bool is_uint(const std::string & s) {
    if (s.empty()) return false;
    for (char c : s) if (!std::isdigit(static_cast<unsigned char>(c))) return false;
    return true;
}

static nl::node npc_node(const std::string & id) {
    nl::node f = nl::nx::add_file("Npc.nx");
    if (!f) return nl::node();
    const std::string img = id + ".img";
    nl::node named = f["Npc"][img.c_str()];
    if (named) return named;
    return f[img.c_str()];
}

static std::vector<int> numeric_frame_ids(nl::node anim) {
    std::vector<int> out;
    if (!anim) return out;
    for (nl::node child : anim) {
        std::string name = child.name();
        if (!name.empty() &&
            std::all_of(name.begin(), name.end(), [](unsigned char c) {
                return std::isdigit(c);
            })) {
            out.push_back(std::atoi(name.c_str()));
        }
    }
    std::sort(out.begin(), out.end());
    return out;
}

static void frame_sources(nl::node frame, std::vector<nl::node> & out) {
    if (frame.data_type() == nl::node::type::bitmap) {
        out.push_back(frame);
        return;
    }
    std::vector<std::pair<int, std::string>> numbered;
    std::vector<std::string> named;
    for (nl::node child : frame) {
        if (child.data_type() != nl::node::type::bitmap) continue;
        std::string name = child.name();
        if (is_uint(name)) numbered.emplace_back(std::atoi(name.c_str()), name);
        else named.push_back(name);
    }
    std::sort(numbered.begin(), numbered.end());
    for (const auto & part : numbered) out.push_back(frame[part.second.c_str()]);
    for (const auto & name : named) out.push_back(frame[name.c_str()]);
}

struct Src {
    int w = 0, h = 0, ox = 0, oy = 0;
    std::vector<unsigned char> own;
    const unsigned char * pixels() const { return own.data(); }
};

static bool decode(nl::node node, Src & src) {
    nl::bitmap bmp = node.get_bitmap();
    if (!bmp) return false;
    src.w = static_cast<int>(bmp.width());
    src.h = static_cast<int>(bmp.height());
    if (!src.w || !src.h) return false;
    const char * compressed = reinterpret_cast<const char *>(bmp.id());
    if (!compressed) return false;
    uint32_t compressed_size = 0;
    std::memcpy(&compressed_size, compressed, sizeof(compressed_size));
    if (compressed_size == 0 || compressed_size > (64u << 20)) return false;
    size_t output_size = static_cast<size_t>(src.w) * src.h * 4;
    src.own.resize(output_size);
    int result = LZ4_decompress_safe(
        compressed + 4, reinterpret_cast<char *>(src.own.data()),
        static_cast<int>(compressed_size), static_cast<int>(output_size));
    if (result < 0) return false;
    nl::node origin = node["origin"];
    if (origin && origin.data_type() == nl::node::type::vector) {
        src.ox = origin.x();
        src.oy = origin.y();
    }
    return true;
}

static bool compose(const std::vector<Src> & sources, std::vector<unsigned char> & canvas,
                    int & width, int & height, int & anchor_x, int & anchor_y) {
    if (sources.empty()) return false;
    int minx = INT_MAX, miny = INT_MAX, maxx = INT_MIN, maxy = INT_MIN;
    for (const Src & src : sources) {
        minx = std::min(minx, -src.ox);
        miny = std::min(miny, -src.oy);
        maxx = std::max(maxx, -src.ox + src.w);
        maxy = std::max(maxy, -src.oy + src.h);
    }
    width = maxx - minx;
    height = maxy - miny;
    if (width <= 0 || height <= 0 || width > 8192 || height > 8192) return false;
    anchor_x = -minx;
    anchor_y = -miny;
    canvas.assign(static_cast<size_t>(width) * height * 4, 0);
    for (const Src & src : sources) {
        int x0 = -src.ox - minx;
        int y0 = -src.oy - miny;
        for (int row = 0; row < src.h; ++row) {
            int dy = y0 + row;
            if (dy < 0 || dy >= height) continue;
            for (int col = 0; col < src.w; ++col) {
                int dx = x0 + col;
                if (dx < 0 || dx >= width) continue;
                const unsigned char * p = src.pixels() +
                    (static_cast<size_t>(row) * src.w + col) * 4;
                unsigned char alpha = p[3];
                if (alpha == 0) continue;
                unsigned char * d = canvas.data() +
                    (static_cast<size_t>(dy) * width + dx) * 4;
                if (alpha == 255) {
                    d[0] = p[2]; d[1] = p[1]; d[2] = p[0]; d[3] = 255;
                } else {
                    int inv = 255 - alpha;
                    d[0] = static_cast<unsigned char>((p[2] * alpha + d[0] * inv) / 255);
                    d[1] = static_cast<unsigned char>((p[1] * alpha + d[1] * inv) / 255);
                    d[2] = static_cast<unsigned char>((p[0] * alpha + d[2] * inv) / 255);
                    d[3] = static_cast<unsigned char>(alpha + (d[3] * inv) / 255);
                }
            }
        }
    }
    return true;
}

static std::string norm_id(const std::string & id) {
    size_t pos = id.find_first_not_of('0');
    return pos == std::string::npos ? "0" : id.substr(pos);
}

static fs::path u8path(const std::string & value) {
    if (value.empty()) return fs::path();
    int size = MultiByteToWideChar(CP_UTF8, 0, value.c_str(), -1, nullptr, 0);
    std::wstring wide(static_cast<size_t>(size > 0 ? size - 1 : 0), L'\0');
    if (size > 1) MultiByteToWideChar(CP_UTF8, 0, value.c_str(), -1, wide.data(), size);
    return fs::path(wide);
}

static int cmd_export(const std::string & outdir, std::string id) {
    nl::node npc = npc_node(id);
    if (!npc) return 2;
    fs::path dir = fs::path(outdir);
    fs::create_directories(dir);
    std::ofstream manifest(dir / "manifest.csv");
    manifest << "\xEF\xBB\xBF" << "id,name,anim,frame,file,w,h,ox,oy,delay\n";
    int written = 0;
    for (nl::node anim : npc) {
        std::string action = anim.name();
        if (action == "info" || action == "link") continue;
        for (int frame_id : numeric_frame_ids(anim)) {
            nl::node frame = anim[std::to_string(frame_id).c_str()];
            if (!frame) continue;
            std::vector<nl::node> sources;
            frame_sources(frame, sources);
            std::vector<Src> decoded;
            for (nl::node source : sources) {
                Src src;
                if (decode(source, src)) decoded.push_back(std::move(src));
            }
            if (decoded.empty()) continue;
            std::vector<unsigned char> canvas;
            int width = 0, height = 0, ox = 0, oy = 0;
            if (!compose(decoded, canvas, width, height, ox, oy)) continue;
            int delay = 0;
            nl::node delay_node = frame["delay"];
            if (delay_node && delay_node.data_type() == nl::node::type::integer)
                delay = static_cast<int>(delay_node.get_integer());
            std::string filename = action + "_" + std::to_string(frame_id) + ".png";
            fs::path png = dir / filename;
            if (stbi_write_png(png.string().c_str(), width, height, 4, canvas.data(),
                               width * 4) == 0) continue;
            manifest << norm_id(id) << ",\"\",\"" << action << "\"," << frame_id
                     << ",\"" << filename << "\"," << width << "," << height
                     << "," << ox << "," << oy << "," << delay << "\n";
            ++written;
        }
    }
    std::cout << "npc_exported=" << (written ? 1 : 0) << " png=" << written << "\n";
    return written ? 0 : 1;
}

int main(int argc, char ** argv) {
    if (argc < 4 || std::string(argv[1]) != "export") {
        std::cerr << "usage: nxnpc export <outdir> --only <id>\n";
        return 1;
    }
    std::string id;
    for (int i = 3; i < argc; ++i) {
        if (std::string(argv[i]) == "--only" && i + 1 < argc) id = argv[++i];
    }
    if (id.empty()) {
        std::cerr << "missing --only <id>\n";
        return 1;
    }
    return cmd_export(argv[2], id);
}
