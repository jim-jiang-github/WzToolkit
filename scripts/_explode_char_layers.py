"""把裸模 dump 的每一帧图层逐块拆开，横向排开贴标签 → .exports/char_parts_exploded.png"""
import sys
from pathlib import Path

sys.path.insert(0, r"C:\Users\JimJiang\Documents\GitHub\WzToolkit\src")
from PIL import Image, ImageDraw

import wztool

sp = wztool._char_spec({"actions": ["stand1", "walk1", "prone"]})
data, outdir, key = wztool._char_dump(sp)

rows = []
for action in ("stand1", "walk1", "prone"):
    fr = next((f for f in data["frames"] if f["action"] == action), None)
    if fr:
        rows.append((action, fr, fr.get("layers") or []))

cell = 130
label_h = 14
cols = max(len(ls) for _a, _f, ls in rows) + 1          # +1: 留一列画合成小图
img = Image.new("RGBA", (cell * cols + 10, (cell + label_h) * len(rows) + 10),
                (24, 26, 30, 255))
draw = ImageDraw.Draw(img)

for ri, (action, fr, ls) in enumerate(rows):
    y = 5 + ri * (cell + label_h)
    # 第 0 列：这一帧合成好的整人（按渲染同款过滤 + z 序）
    layers = []
    for L in ls:
        if wztool._is_noise(outdir / L["img"]):
            continue
        if L.get("slot") == "head" and __import__("re").search(
                r"_(?:lefEar|highlefEar|ear)\.png$", L["img"]):
            continue
        x, py = wztool._char_layer_xy(L, fr.get("anchors") or {})
        layers.append((wztool._char_rank(L, action), x, py, L))
    layers.sort(key=lambda t: t[0])
    xs = [x for _r, x, _y, _L in layers]
    ys = [y for _r, _x, y, _L in layers]
    we = [x + L["w"] for _r, x, _y, L in layers]
    he = [y + L["h"] for _r, _x, y, L in layers]
    x0, y0 = min(xs), min(ys)
    x1, y1 = max(we), max(he)
    comp = Image.new("RGBA", (max(1, x1 - x0), max(1, y1 - y0)), (0, 0, 0, 0))
    for _r, x, y, L in layers:
        comp.alpha_composite(Image.open(outdir / L["img"]).convert("RGBA"), (x - x0, y - y0))
    img.alpha_composite(comp, (10 + (cell - comp.width) // 2, y + (cell - comp.height) // 2))
    draw.text((10, y + cell + 1), f"[{action}] 合成", fill=(160, 200, 160, 255))

    for ci, L in enumerate(ls):
        x = 10 + (ci + 1) * cell
        piece = Image.open(outdir / L["img"]).convert("RGBA")
        img.alpha_composite(piece, (x + (cell - piece.width) // 2,
                                    y + (cell - piece.height) // 2))
        tag = f"{L.get('slot')}/{L.get('z')}"
        draw.text((x, y + cell + 1), tag[:22], fill=(150, 170, 200, 255))
        draw.text((x, y + cell + 1 + label_h - 3), L["img"].rsplit("_", 1)[-1][:-4],
                  fill=(120, 130, 150, 255))

out = wztool.EXPORTS / "char_parts_exploded.png"
img.save(out)
print("saved:", out, img.size)
