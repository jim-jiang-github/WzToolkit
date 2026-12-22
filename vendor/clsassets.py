"""怀旧服角色 / 怪物 / 宠物 / 技能 / 特效素材目录。

素材数据来自两处：

* ``spritesheet_*.bundle``：贴图矩形、轴心与帧路径（由 ``clssprite`` 建索引）；
* ``json_*.bundle``：WZJS 资源树、中文名表和部分帧延迟。

这里不把几十万张 PNG 预先展开到磁盘。转换阶段只生成紧凑目录，实际取帧时再
按 spritesheet 注册表裁图。导出仍会逐帧写成 PNG，并附 manifest，便于训练集
或动画工具直接使用。
"""
from __future__ import annotations

import json
import re
import urllib.parse
from bisect import bisect_left
from collections import Counter
from pathlib import Path

CATALOG_VERSION = 4
CATEGORY_ORDER = ("character", "mob", "pet", "skill", "effect")
CATEGORY_LABELS = {
    "character": "人物素材",
    "mob": "怪物素材",
    "pet": "宠物素材",
    "skill": "技能特效",
    "effect": "通用特效",
}

CHAR_SLOT_GROUPS = {
    "hair": "hair",
    "face": "face",
    "cap": "cap",
    "coat": "coat",
    "pants": "pants",
    "longcoat": "longcoat",
    "shoes": "shoes",
    "glove": "glove",
    "cape": "cape",
    "shield": "shield",
    "weapon": "weapon",
    "accessory": "accessory",
    "ring": "ring",
    "petequip": "petequip",
    "tamingmob": "tamingmob",
    "afterimage": "afterimage",
    "dragon": "dragon",
}


def clean_id(value: str) -> str:
    value = str(value or "").strip()
    return value.lstrip("0") or ("0" if value else "")


def classify_key(key: str):
    """注册表键 → (category, group, asset_id, root_path)。

    ``asset_id`` 对齐现有界面的写法（怪物/技能去前导零，人物保留 8 位），
    ``root_path`` 始终是注册表里的原始根，用于定位帧。
    """
    parts = key.split("/")
    if len(parts) < 2:
        return None
    top = parts[0]
    if top == "Character":
        if len(parts) < 3:
            return None
        slot, ident = parts[1], parts[2]
        if slot.isdigit() and len(slot) >= 8:
            # 人物肤色实际是 body (00002xxx) + head (00012xxx) 两份资源。
            # 列表只出 body 一份，并把对应 head 根挂到条目上。
            if slot.startswith("00012"):
                return "character", "skin_head", slot, f"Character/{slot}"
            return "character", "skin", slot, f"Character/{slot}"
        group = CHAR_SLOT_GROUPS.get(slot.lower())
        if not group:
            return None
        return "character", group, ident, f"Character/{slot}/{ident}"
    if top == "Mob" and len(parts) >= 2 and parts[1].isdigit():
        raw_id = parts[1]
        return "mob", "all", clean_id(raw_id), f"Mob/{raw_id}"
    if top == "Item" and len(parts) >= 3 and parts[1] == "Pet" and parts[2].isdigit():
        raw_id = parts[2]
        return "pet", "all", clean_id(raw_id), f"Item/Pet/{raw_id}"
    if top == "Skill" and len(parts) >= 2:
        job = parts[1]
        if len(parts) >= 4 and parts[2] == "skill" and parts[3].isdigit():
            raw_id = parts[3]
            return "skill", job, clean_id(raw_id), f"Skill/{job}/skill/{raw_id}"
        if len(parts) >= 4 and parts[2] not in ("info", "skill"):
            # 龙 / 怪物技能 / Attacktype：Skill/<类>/<id>/...
            return "skill", job.lower(), clean_id(parts[2]), f"Skill/{job}/{parts[2]}"
        return None                       # 只有 info/icon 的页不单独当素材
    if top == "Effect" and len(parts) >= 3:
        # Effect/<集>/<特效名>/...：/每个特效名作为一个可选素材，后续路径
        # 作为序列与帧；这样 BasicEff/NoRed0、SetEff/0 等都能单独浏览导出。
        group, ident = parts[1], parts[2]
        return "effect", group, ident, f"Effect/{group}/{ident}"
    return None


def _as_bytes(value) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8", "surrogateescape")
    try:
        return bytes(value)
    except Exception:                         # noqa: BLE001
        return b""


def _json_text(text_asset) -> dict | None:
    raw = _as_bytes(getattr(text_asset, "m_Script", b""))
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            obj = json.loads(raw.decode(enc))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _name_map(table: dict, field: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in table.items():
        if not isinstance(key, str) or not key.isdigit() or not isinstance(value, dict):
            continue
        name = value.get(field) or value.get("name") or value.get("Name") or ""
        if name:
            out[clean_id(key)] = str(name)
    return out


def _node_props(page: dict, node) -> dict:
    """Canvas 节点的直接属性：delay / origin / z / map。"""
    nodes = page["nodes"]
    out = {}
    for ci in node.children:
        child = nodes[ci]
        if child.name in ("delay", "origin", "z", "map"):
            out[child.name] = child
    return out


def _take_doc_meta(meta: dict, key: str, page: dict, node) -> None:
    props = _node_props(page, node)
    rec = {}
    delay = props.get("delay")
    if delay is not None and isinstance(delay.value, (int, float)):
        rec["d"] = max(0, int(delay.value))
    origin = props.get("origin")
    if origin is not None and isinstance(origin.value, tuple):
        rec["o"] = [int(origin.value[0]), int(origin.value[1])]
    z = props.get("z")
    if z is not None and isinstance(z.value, str) and z.value:
        rec["z"] = z.value
    map_node = props.get("map")
    if map_node is not None:
        mv = {}
        for ci in map_node.children:
            child = page["nodes"][ci]
            if isinstance(child.value, tuple):
                mv[child.name] = [int(child.value[0]), int(child.value[1])]
        if mv:
            rec["m"] = mv
    if rec:
        meta[key] = rec


def _is_wzjs(raw: bytes) -> bool:
    return len(raw) >= 0x20 and b"WZJS" in raw[:512]


def build_catalog(w_dir: Path, registry: dict, stamp: str, progress=None) -> dict:
    """扫描怀旧服 json/spritesheet 数据，生成可缓存的素材目录。

    progress(stage, done, total) 可选。目录只记录素材元数据，不落帧 PNG。
    """
    from vendor.cls_adapter import load_bundle, parse_wzjs

    w_root = Path(w_dir) / "w"
    bundles = sorted(w_root.glob("json_*.bundle"))
    names: dict[str, dict[str, str]] = {
        "mob": {}, "pet": {}, "skill": {}, "item": {},
    }
    docs: dict[str, dict] = {}
    frame_meta: dict[str, dict] = {}

    for bi, bpath in enumerate(bundles):
        if progress:
            progress(f"扫描怀旧服资源目录 {bi + 1}/{len(bundles)}：{bpath.name[:22]}…",
                     bi, len(bundles))
        try:
            env = load_bundle(bpath, source_dir=w_root)
        except Exception:                    # noqa: BLE001
            continue
        for obj in env.objects:
            if obj.type.name == "TextAsset":
                try:
                    data = obj.read()
                    nm = str(getattr(data, "m_Name", "") or "")
                    if nm not in ("Mob", "Pet", "Skill", "Item"):
                        continue
                    table = _json_text(data)
                except Exception:            # noqa: BLE001
                    continue
                if not table or len(table) < 20:
                    continue
                field = "Name" if nm == "Skill" else "name"
                cand = _name_map(table, field)
                if len(cand) > len(names[nm.lower()]):
                    names[nm.lower()] = cand
                continue
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                raw = obj.get_raw_data()
            except Exception:                # noqa: BLE001
                continue
            if not _is_wzjs(raw):
                continue
            try:
                page = parse_wzjs(raw)
            except Exception:                # noqa: BLE001
                continue
            root_path = page["root_path"]
            docs[root_path] = {
                "b": bpath.name,
                "p": int(obj.path_id),
                "n": str(page.get("name") or ""),
            }
            # 人物 50 万帧的元数据太大，留到渲染时按单个部件读取；其余类别
            # 建立索引时顺手收下延迟与 origin，界面播放/导出无需重开数据包。
            if not root_path.startswith("Character/"):
                for node in page["nodes"]:
                    if node.type != 18:          # TYPE_CANVAS
                        continue
                    full = f"{root_path}/{node.path}" if node.path else root_path
                    _take_doc_meta(frame_meta, full, page, node)

    # 注册表按素材根聚合。这里保留所有主帧路径；inlink 仍由地图/掉落注册表处理。
    assets: dict[str, dict[str, dict[str, dict]]] = {c: {} for c in CATEGORY_ORDER}
    icon_score: dict[tuple[str, str, str], tuple[int, str]] = {}

    def icon_weight(cat: str, rel: str) -> int:
        low = rel.lower()
        score = 0
        if low.endswith("/icon") or low == "icon":
            score += 100
        if any(t in low for t in ("stand/", "stand0/", "stand1/", "default/", "front/")):
            score += 50
        if "/0" in f"/{low}":
            score += 20
        if "disabled" in low or "mouseover" in low:
            score -= 40
        if cat == "effect":
            score += 10
        return score

    for key in registry:
        info = classify_key(key)
        if not info:
            continue
        cat, group, ident, root = info
        if cat not in assets:
            continue
        rel = key[len(root) + 1:] if key.startswith(root + "/") else ""
        if not rel:
            continue
        parts = rel.split("/")
        action = parts[0]
        frame_no = 0
        for seg in parts[1:]:
            if seg.isdigit():
                frame_no = int(seg)
                break
        g = assets[cat].setdefault(group, {})
        ent = g.get(ident)
        if ent is not None and ent.get("root") != root:
            # 极少数 WZ 同名页（例如 job 目录与具体技能同号）不能互相覆盖。
            continue
        if ent is None:
            ent = {"id": ident, "group": group, "name": "", "root": root,
                   "frames": 0, "actions": set(), "doc": docs.get(root)}
            g[ident] = ent
        ent["frames"] += 1
        ent["actions"].add(action)
        score = icon_weight(cat, rel)
        old = icon_score.get((cat, group, ident))
        if old is None or score > old[0]:
            icon_score[(cat, group, ident)] = (score, key)

    # 人物 body/head 成对；界面用 body 作为肤色条目，同时保留 head 根便于合成。
    skin_group = assets["character"].get("skin", {})
    head_group = assets["character"].get("skin_head", {})
    for ident, ent in skin_group.items():
        head_id = ident[:3] + "1" + ident[4:] if len(ident) == 8 else ""
        if head_id in head_group:
            ent["head_root"] = head_group[head_id]["root"]
            ent["extra_roots"] = [head_group[head_id]["root"]]
            ent["frames"] += int(head_group[head_id].get("frames") or 0)

    for cat, groups in assets.items():
        for group, items in groups.items():
            for ident, ent in items.items():
                if cat == "mob":
                    ent["name"] = names["mob"].get(ident, "")
                elif cat == "pet":
                    ent["name"] = names["pet"].get(ident, "")
                elif cat == "skill":
                    ent["name"] = (names["skill"].get(ident, "")
                                   if str(ent.get("group") or "").isdigit() else "")
                elif cat == "character":
                    ent["name"] = names["item"].get(clean_id(ident), "")
                ent["actions"] = sorted(ent["actions"])
                ent["icon"] = icon_score.get((cat, group, ident), (0, ""))[1]
                if ent.get("doc") is None:
                    ent.pop("doc", None)

    summary: dict[str, dict] = {}
    for cat in CATEGORY_ORDER:
        groups_out = {}
        total_assets = total_frames = 0
        for group, items in sorted(assets[cat].items()):
            if group == "skin_head":
                continue
            n_assets = len(items)
            n_frames = sum(int(v["frames"]) for v in items.values())
            total_assets += n_assets
            total_frames += n_frames
            groups_out[group] = {"count": n_assets, "frames": n_frames}
        summary[cat] = {"count": total_assets, "frames": total_frames,
                        "groups": groups_out}

    # skin_head 去重后不进入最终目录树；人物肤色条目已带 head_root。
    char_groups = assets["character"]
    char_groups.pop("skin_head", None)

    return {
        "ver": CATALOG_VERSION,
        "stamp": stamp,
        "summary": summary,
        "assets": assets,
        "meta": frame_meta,
    }


def iter_assets(catalog: dict, cat: str, group: str = ""):
    groups = (catalog.get("assets") or {}).get(cat) or {}
    if group:
        groups = {group: groups.get(group) or {}}
    for gname, items in groups.items():
        for ident, ent in items.items():
            yield gname, ident, ent


def frame_keys(registry: dict, root: str) -> list[str]:
    prefix = root + "/"
    return [k for k in registry if k.startswith(prefix)]


def build_root_index(registry: dict, roots) -> dict[str, list[str]]:
    """一次排序后按素材根切出帧键，避免每次点素材都扫 60 万条注册表。"""
    ordered = sorted(registry)
    out: dict[str, list[str]] = {}
    for root in roots:
        if not root:
            continue
        lo = bisect_left(ordered, root + "/")
        hi = bisect_left(ordered, root + "0")
        out[root] = ordered[lo:hi] if hi > lo else []
    return out


def _natural_key(value: str):
    return [int(p) if p.isdigit() else p.lower()
            for p in re.split(r"(\d+)", value)]


def frame_record(key: str, entry: dict, meta: dict, root: str, cat: str,
                 img_key: str | None = None) -> dict:
    rel = key[len(root) + 1:] if key.startswith(root + "/") else key
    parts = rel.split("/")
    frame_no = 0
    for seg in parts[1:]:
        if seg.isdigit():
            frame_no = int(seg)
            break
    w = int(entry.get("w") or 0)
    h = int(entry.get("h") or 0)
    px = float(entry.get("px") or 0.0)
    py = float(entry.get("py") or 0.0)
    ox = round(w * px)
    oy = round(h * (1.0 - py))
    md = meta.get(key) or {}
    delay = int(md.get("d") or 120)
    img_key = str(img_key or key)
    return {
        "key": key,
        "img_key": img_key,
        "file": rel + ".png",
        "rel": rel,
        "anim": parts[0] if parts else "",
        "frame": frame_no,
        "w": w,
        "h": h,
        "ox": ox,
        "oy": oy,
        "ax": ox,
        "ay": oy,
        "delay": delay,
        "url": "/api/cls/frame?k=" + urllib.parse.quote(img_key, safe=""),
    }


def asset_detail(registry: dict, catalog: dict, cat: str, group: str, ident: str,
                 layer_filter: str = "", root_index: dict | None = None,
                 inlink_reg: dict | None = None,
                 inlink_root_index: dict | None = None) -> dict:
    items = ((catalog.get("assets") or {}).get(cat) or {}).get(group) or {}
    ent = items.get(ident)
    if ent is None:
        raise KeyError(f"{cat}/{group}/{ident}")
    root = ent["root"]
    meta = catalog.get("meta") or {}
    recs = []
    roots = [root] + [r for r in (ent.get("extra_roots") or []) if r and r != root]
    sources = [(registry, root_index)]
    if inlink_reg:
        sources.append((inlink_reg, inlink_root_index))
    for src, index in sources:
        for fr_root in roots:
            keys = (index.get(fr_root) or []) if index is not None \
                else frame_keys(src, fr_root)
            for key in sorted(keys, key=_natural_key):
                entry = src.get(key)
                if entry:
                    recs.append(frame_record(
                        key, entry, meta, fr_root, cat,
                        img_key=entry.get("alias") or key))
    if not recs:
        return {"id": ident, "group": group, "name": ent.get("name", ""),
                "frames": [], "actions": [], "count": 0, "root": root}

    if cat in ("skill", "effect"):
        # 技能各等级通常复用同一套贴图；每个序列保留最高等级帧，避免把
        # level/1..20 重复导 20 份。原始完整帧仍在注册表中，可按需扩展。
        chosen: dict[tuple[str, int], tuple[int, dict]] = {}
        icon_recs = []
        for rec in recs:
            rel = rec["rel"]
            if rel in ("icon", "iconDisabled", "iconMouseOver"):
                icon_recs.append(rec)
                continue
            parts = rel.split("/")
            level = 0
            if len(parts) >= 3 and parts[0] == "level" and parts[1].isdigit():
                level = int(parts[1])
                parts = parts[2:]
            frame_no = int(parts[-1]) if parts and parts[-1].isdigit() else 0
            seq_parts = parts[:-1] if parts and parts[-1].isdigit() else parts
            seq = "/".join(seq_parts) or "effect"
            rec = {**rec, "anim": seq, "frame": frame_no}
            k = (seq, frame_no)
            old = chosen.get(k)
            if old is None or level > old[0]:
                chosen[k] = (level, rec)
        seq_map: dict[str, list[dict]] = {}
        for (seq, _frame_no), (_level, rec) in sorted(
                chosen.items(), key=lambda kv: (_natural_key(kv[0][0]), kv[0][1])):
            seq_map.setdefault(seq, []).append(rec)
        seqs = []
        for seq, frames in sorted(seq_map.items(), key=lambda kv: _natural_key(kv[0])):
            seqs.append({"name": seq, "frames": frames})
        return {
            "id": ident, "group": group, "name": ent.get("name", ""),
            "root": root, "count": sum(len(x["frames"]) for x in seqs),
            "icons": icon_recs, "seqs": seqs,
        }

    # 人物部件通常还带 backDefault/default 等兜底动作，原样保留。
    frames = recs
    if layer_filter:
        frames = [f for f in frames if f["anim"] == layer_filter]
    actions = sorted({f["anim"] for f in frames}, key=_natural_key)
    return {
        "id": ident, "group": group, "name": ent.get("name", ""),
        "root": root, "count": len(frames), "frames": frames,
        "actions": actions,
    }


def list_rows(catalog: dict, cat: str, group: str = "", q: str = "") -> dict:
    groups = (catalog.get("assets") or {}).get(cat) or {}
    if group:
        groups = {group: groups.get(group) or {}}
    query = (q or "").strip().lower()
    rows = []
    for gname, items in groups.items():
        for ident, ent in items.items():
            name = str(ent.get("name") or "")
            if query and query not in ident.lower() and query not in name.lower():
                continue
            icon_key = ent.get("icon") or ""
            rows.append({
                "id": ident, "group": gname, "name": name,
                "frames": int(ent.get("frames") or 0),
                "anims": len(ent.get("actions") or []),
                "actions": list(ent.get("actions") or []),
                "icon_url": ("/api/cls/frame?k=" + urllib.parse.quote(icon_key, safe=""))
                            if icon_key else "",
                "head_root": ent.get("head_root") or "",
            })
    rows.sort(key=lambda r: _natural_key(r["id"]))
    return {"items": rows, "count": len(rows),
            "groups": sorted(groups, key=_natural_key)}


def asset_root(catalog: dict, cat: str, group: str, ident: str) -> tuple[dict, str]:
    items = ((catalog.get("assets") or {}).get(cat) or {}).get(group) or {}
    ent = items.get(ident)
    if ent is None:
        raise KeyError(f"{cat}/{group}/{ident}")
    return ent, ent["root"]
