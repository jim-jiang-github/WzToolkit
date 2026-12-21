"""WZJS v5/v6 文档驱动。

raw 为 json_573635e1*.bundle 中 MonoBehaviour 的 get_raw_data() 结果。
驱动把它归一化为 cls_plugin_api.Node 组成的 MapDocument。
"""
from __future__ import annotations

import struct

from vendor.cls_plugin_api import (
    Node,
    TYPE_CANVAS,
    TYPE_FLOAT,
    TYPE_INT,
    TYPE_STR,
    TYPE_SUB,
    TYPE_VEC,
    WzjsError,
)


MAGIC = b"WZJS"
SUPPORTED_VERSIONS = (5, 6)


def _locate_blob(raw: bytes) -> tuple[str, int, tuple[int, ...], bytes]:
    if len(raw) < 0x20:
        raise WzjsError("MonoBehaviour raw 过短")
    nl = struct.unpack_from("<I", raw, 0x1C)[0]
    if nl > len(raw) - 0x20:
        raise WzjsError("m_Name 长度无效")
    name = raw[0x20:0x20 + nl].decode("ascii", "replace")
    pos = (0x20 + nl + 3) & ~3
    if pos + 0x90 > len(raw):
        raise WzjsError("WZJS 类字段不完整")
    fields = struct.unpack_from("<36I", raw, pos)
    blob_len = fields[35]
    blob_start = pos + 0x90
    blob = raw[blob_start:blob_start + blob_len]
    if len(blob) != blob_len:
        raise WzjsError("WZJS 数据被截断")
    return name, pos, fields, blob


def probe(raw: bytes, _context) -> int | None:
    """匹配 WZJS 外层 MonoBehaviour 并读取内层 blob 的版本号。"""
    try:
        _name, _pos, _fields, blob = _locate_blob(raw)
    except (WzjsError, struct.error, ValueError):
        return None
    if len(blob) < 8 or blob[:4] != MAGIC:
        return None
    version = struct.unpack_from("<I", blob, 4)[0]
    return 500 + version if version in SUPPORTED_VERSIONS else None


def parse_blob(raw: bytes) -> dict:
    name, _pos, f, blob = _locate_blob(raw)
    if blob[:4] != MAGIC:
        raise WzjsError(f"bad magic {blob[:4]!r}")
    version = struct.unpack_from("<I", blob, 4)[0]
    if version not in SUPPORTED_VERSIONS:
        raise WzjsError(
            f"unsupported version {version} (supported: {SUPPORTED_VERSIONS})"
        )

    n, rec_off, _perm_cnt, _perm_off = f[0], f[1], f[2], f[3]
    cols = [(f[4 + 2 * i], f[5 + 2 * i]) for i in range(11)]
    _int_cnt, int_off = cols[3]
    _flt_cnt, flt_off = cols[5]
    _vec_cnt, vec_off = cols[6]
    name_cnt, name_off, name_tab = f[26], f[27], f[28]
    path_cnt, path_off, path_tab = f[29], f[30], f[31]
    str_cnt, str_off, str_tab = f[32], f[33], f[34]

    def blob_table(base: int, tab: int, cnt: int) -> list[str]:
        if cnt == 0:
            return []
        bounds = [struct.unpack_from("<I", blob, tab + 4 * i)[0] for i in range(cnt + 1)]
        return [
            blob[base + bounds[i]:base + bounds[i + 1]].decode("utf-8", "replace")
            for i in range(cnt)
        ]

    names = blob_table(name_off, name_tab, name_cnt)
    paths = blob_table(path_off, path_tab, path_cnt)
    strs = blob_table(str_off, str_tab, str_cnt)

    def ints(i: int) -> int:
        return struct.unpack_from("<i", blob, int_off + 4 * i)[0]

    def flts(i: int) -> float:
        return struct.unpack_from("<f", blob, flt_off + 4 * i)[0]

    def vec(i: int) -> tuple[int, int]:
        return (
            round(struct.unpack_from("<f", blob, vec_off + 8 * i)[0]),
            round(struct.unpack_from("<f", blob, vec_off + 8 * i + 4)[0]),
        )

    root_path = ""
    nodes: list[Node] = []
    used_paths = set()
    recs = []
    for i in range(n):
        t, nm, val, fc, cc, par, pidx, dfs = struct.unpack_from("<8i", blob, rec_off + 32 * i)
        recs.append((t, nm, val, fc, cc, par, pidx, dfs))
        used_paths.add(pidx)
        if par < 0:
            root_path = paths[pidx] if paths else names[nm]

    for i, (t, nm, val, fc, cc, par, _pidx, _dfs) in enumerate(recs):
        nm_str = names[nm] if nm >= 0 else ""
        if par < 0:
            path = root_path
        elif recs[par][5] < 0:
            path = nm_str
        else:
            path = nodes[par].path + "/" + nm_str
        if t == TYPE_SUB:
            value = None
        elif t == TYPE_INT:
            value = ints(val)
        elif t == TYPE_FLOAT:
            value = flts(val)
        elif t == TYPE_STR:
            value = strs[val]
        elif t == TYPE_VEC:
            value = vec(val)
        elif t == TYPE_CANVAS:
            value = None
        else:
            value = val
        nodes.append(Node(i, t, nm_str, path, value, par, fc, cc))

    if paths:
        for nd in nodes:
            actual = paths[recs[nd.idx][6]]
            if nd.path != actual:
                raise WzjsError(f"path mismatch node{nd.idx}: {nd.path!r} != {actual!r}")
    extra_paths = [p for i, p in enumerate(paths) if i not in used_paths]
    return {
        "name": name,
        "root_path": root_path,
        "nodes": nodes,
        "extra_paths": extra_paths,
        "raw_fields": f,
        "format_version": version,
    }


class _WzjsDriver:
    def decode(self, raw: bytes, _context) -> dict:
        return parse_blob(raw)


def create_driver(_context):
    return _WzjsDriver()
