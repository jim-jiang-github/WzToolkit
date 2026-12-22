# -*- coding: utf-8 -*-
"""把 nxchar maps 导出的 JSONL 聚合成怀旧服人物用的紧凑锚点索引。

只保留怀旧服 catalog 里实际存在的物品、10 个常用动作和拼装需要的 map 键，
输出 vendor/cls_char_anchors.json.gz。
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path


ACTIONS = {"stand1", "stand2", "walk1", "walk2", "swingO1",
           "swingO2", "swingO3", "swingOF", "jump", "alert"}
STATIC_ANIMS = {"default", "backDefault"}
GROUPS = ("hair", "face", "cap", "coat", "pants", "longcoat",
          "shoes", "glove", "cape", "shield", "skin", "head")
KEEP_KEYS = {
    "hair": {"brow"}, "face": {"brow"}, "cap": {"brow"},
    "coat": {"navel"}, "longcoat": {"navel"}, "pants": {"navel"},
    "shoes": {"navel"}, "glove": {"navel"}, "cape": {"navel"},
    "shield": {"navel", "hand", "handMove"},
    "skin": {"navel", "neck", "hand", "handMove"},
    "head": {"neck", "brow"},
}


def _vec(v):
    if isinstance(v, (list, tuple)) and len(v) == 2:
        return [int(v[0]), int(v[1])]
    return None


def load_catalog(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--maps-dir", action="append", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    catalog = load_catalog(Path(args.catalog))
    char = (catalog.get("assets") or {}).get("character") or {}
    allowed = {g: set((char.get(g) or {}).keys()) for g in GROUPS}
    allowed["head"] = {"000120" + sid[-2:] for sid in allowed.get("skin") or ()}

    maps: dict = {g: {} for g in GROUPS}
    files = []
    for d in args.maps_dir:
        p = Path(d)
        files += sorted(p.glob("*.jsonl"))
    for fp in files:
        slot = fp.stem
        if slot not in allowed:
            continue
        keep = KEEP_KEYS[slot]
        with fp.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                ident = str(rec.get("id") or "")
                if ident not in allowed[slot]:
                    continue
                anim = str(rec.get("anim") or "")
                if anim not in ACTIONS and anim not in STATIC_ANIMS:
                    continue
                mp = {k: _vec(v) for k, v in (rec.get("map") or {}).items()
                      if k in keep}
                mp = {k: v for k, v in mp.items() if v is not None}
                if not mp:
                    continue
                part = str(rec.get("part") or "")
                frame = str(rec.get("frame") or "")
                layer = part or frame
                if not layer:
                    continue
                item = maps[slot].setdefault(ident, {})
                if anim in STATIC_ANIMS:
                    item.setdefault(anim, {})[layer] = mp
                else:
                    item.setdefault(anim, {}).setdefault(frame, {})[layer] = mp

    # 从 skin/head 的 map 里汇总每个动作帧的参考锚点
    anchors: dict = {}
    for sid in sorted(allowed.get("skin") or ()):
        sitem = maps["skin"].get(sid) or {}
        head_id = "000120" + sid[-2:]
        hitem = maps["head"].get(head_id) or {}
        hstatic = None
        for anim in ("stand1", "walk1", "default"):
            frames = hitem.get(anim) or {}
            for fr in ("0", "front", ""):
                m = (frames.get(fr) or {}).get("head")
                if m and "neck" in m and "brow" in m:
                    hstatic = m
                    break
            if hstatic:
                break
        if not hstatic:
            for anim in hitem.values():
                for row in anim.values():
                    m = row.get("head") if isinstance(row, dict) else None
                    if isinstance(m, dict) and "neck" in m and "brow" in m:
                        hstatic = m
                        break
                if hstatic:
                    break
        ax = {}
        for act, frames in sitem.items():
            if act not in ACTIONS:
                continue
            for fr, layers in frames.items():
                body = layers.get("body") or {}
                arm = layers.get("arm") or {}
                navel = body.get("navel")
                neck = body.get("neck")
                if not navel or not neck:
                    continue
                arm_hand = arm.get("hand")
                arm_navel = arm.get("navel")
                if arm_hand and arm_navel:
                    hand = [arm_hand[0] - arm_navel[0] + navel[0],
                            arm_hand[1] - arm_navel[1] + navel[1]]
                else:
                    hand = list(navel)
                hm = (layers.get("lHand") or {}).get("handMove") \
                    or (layers.get("rHand") or {}).get("handMove") \
                    or (layers.get("handBelowWeapon") or {}).get("handMove") \
                    or [0, 0]
                hneck = (hstatic or {}).get("neck") or [0, 15]
                hbrow = (hstatic or {}).get("brow") or [-4, -5]
                ax.setdefault(act, {})[fr] = {
                    "navel": navel, "neck": neck, "armHand": hand,
                    "handMove": hm, "headNeck": hneck, "headBrow": hbrow,
                }
        if ax:
            anchors[sid] = ax

    out = {"v": 1, "anchors": anchors, "maps": maps}
    op = Path(args.out)
    op.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(op, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(json.dumps({
        "out": str(op), "bytes": op.stat().st_size,
        "anchors": len(anchors),
        "maps": {g: len(maps[g]) for g in GROUPS},
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
