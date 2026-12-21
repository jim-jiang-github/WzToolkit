"""spritesheet MonoBehaviour 描述符驱动，输出统一 SpriteDescriptor。"""
from __future__ import annotations

import struct


SCRIPT_SIG = bytes.fromhex("010000000f10bbfe")


def parse_desc(raw: bytes) -> dict:
    if len(raw) < 0x20 or raw[0x10:0x18] != SCRIPT_SIG:
        raise ValueError("not a spritesheet descriptor")
    nl = struct.unpack_from("<I", raw, 0x1C)[0]
    name = raw[0x20:0x20 + nl].decode("utf-8", "replace")
    p = (0x20 + nl + 3) & ~3
    pl = struct.unpack_from("<I", raw, p)[0]
    p += 4
    wz = raw[p:p + pl].decode("utf-8", "replace")
    p = (p + pl + 3) & ~3
    n_atlas = struct.unpack_from("<I", raw, p)[0]
    p += 4
    atlases = []
    for _ in range(n_atlas):
        hl = struct.unpack_from("<I", raw, p)[0]
        p += 4
        atlases.append(raw[p:p + hl].decode("ascii", "replace"))
        p = (p + hl + 3) & ~3
        p += 8
    fc = struct.unpack_from("<I", raw, p)[0]
    p += 4
    frames = []
    for _ in range(fc):
        fl = struct.unpack_from("<I", raw, p)[0]
        p += 4
        sub = raw[p:p + fl].decode("utf-8", "replace")
        p = (p + fl + 3) & ~3
        ai = struct.unpack_from("<I", raw, p)[0]
        if ai >= n_atlas:
            fv = struct.unpack_from("<f", raw, p)[0]
            ai = int(fv) if fv < n_atlas else 0
        x, y, w, h, px, py = struct.unpack_from("<6f", raw, p + 4)
        p += 28
        frames.append((ai, sub, int(x), int(y), int(w), int(h), px, py))

    inlinks: list[tuple] = []

    def _list(pos: int, with_pivot: bool):
        if pos + 4 > len(raw):
            return [], pos
        n = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        out = []
        for _ in range(n):
            if pos + 4 > len(raw):
                return out, None
            ln = struct.unpack_from("<I", raw, pos)[0]
            if ln == 0 or ln > 256 or pos + 4 + ln > len(raw):
                return out, None
            sub = raw[pos + 4:pos + 4 + ln].decode("utf-8", "replace")
            pos = (pos + 4 + ln + 3) & ~3
            if pos + 4 > len(raw):
                return out, None
            target = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
            px = py = None
            if with_pivot:
                if pos + 8 > len(raw):
                    return out, None
                px, py = struct.unpack_from("<2f", raw, pos)
                pos += 8
            out.append((sub, target, px, py))
        return out, pos

    l1, p2 = _list(p, False)
    inlinks.extend(l1)
    if p2 is not None:
        l2, _p3 = _list(p2, True)
        inlinks.extend(l2)
    return {
        "name": name,
        "wzpath": wz,
        "atlases": atlases,
        "frames": frames,
        "inlinks": inlinks,
        "end": p,
    }


class _SpriteDriver:
    def decode(self, raw: bytes, _context) -> dict:
        return parse_desc(raw)


def create_driver(_context):
    return _SpriteDriver()
