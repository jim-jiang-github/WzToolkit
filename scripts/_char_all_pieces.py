"""裸模全部动作的全部部件原图，按分类密集平铺进一张 PNG → .exports/char_parts_all_pieces.png

同分类 (slot/z) 的块排在一起，每块 1px 间隔；每块的原图路径和在图里的位置
写进 char_parts_all_pieces.json（引擎取件用，页面肉眼对图也够用）。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, r"C:\Users\JimJiang\Documents\GitHub\WzToolkit\src")
from PIL import Image

import wztool

ACTIONS = ["stand1", "walk1", "jump", "prone", "ladder", "rope", "sit",
           "alert", "hurt1"]
sp = wztool._char_spec({"actions": ACTIONS})
data, outdir, key = wztool._char_dump(sp)

# 收集全部帧的全部层，按 (slot, z) 分类去重（同分类内按动作/帧排序）
groups: dict[tuple, list[dict]] = {}
seen: dict[str, dict] = {}
order: list[tuple] = []
for fr in data["frames"]:
    for L in fr.get("layers") or []:
        img = L["img"]
        if img in seen:
            seen[img]["actions"].append(f"{fr['action']}:{fr['frame']}")
            continue
        gk = (L.get("slot"), L.get("z"))
        if gk not in groups:
            groups[gk] = []
            order.append(gk)
        info = {**L, "actions": [f"{fr['action']}:{fr['frame']}"]}
        groups[gk].append(info)
        seen[img] = info

PAD = 2
ROW_H = max(L["h"] for g in groups.values() for L in g) + 18   # 行高 + 标签
rows = []
for gk in order:
    pieces = groups[gk]
    w = sum(L["w"] + PAD for L in pieces)
    rows.append({"key": f"{gk[0]}/{gk[1]}", "pieces": pieces, "w": w})

atlas_w = max(r["w"] for r in rows) + PAD
atlas_h = sum(ROW_H for _r in rows) + PAD
atlas = Image.new("RGBA", (atlas_w, atlas_h), (0, 0, 0, 0))
meta = []
cur_y = PAD
for row in rows:
    cur_x = PAD
    cells = []
    for L in row["pieces"]:
        atlas.alpha_composite(Image.open(outdir / L["img"]).convert("RGBA"),
                              (cur_x, cur_y))
        cells.append({"img": L["img"], "x": cur_x, "y": cur_y,
                      "w": L["w"], "h": L["h"], "ox": L.get("ox"), "oy": L.get("oy"),
                      "actions": L["actions"]})
        cur_x += L["w"] + PAD
    meta.append({"group": row["key"], "y": cur_y, "h": ROW_H, "cells": cells})
    cur_y += ROW_H

out_png = wztool.EXPORTS / "char_parts_all_pieces.png"
out_json = wztool.EXPORTS / "char_parts_all_pieces.json"
atlas.save(out_png)
atlas.save(wztool.EXPORTS / "char_parts_all_pieces_transparent.png")
out_json.write_text(json.dumps({
    "dump_dir": str(outdir), "spec": sp,
    "groups": meta,
}, ensure_ascii=False, indent=1), encoding="utf-8")
print("saved:", out_png, atlas.size, "| groups:", len(meta),
      "| pieces:", sum(len(m["cells"]) for m in meta))
