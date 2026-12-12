import json
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

base = Path(r"C:\Users\JimJiang\Documents\GitHub\WzToolkit\.exports\chars"
            r"\s0_00030000_00020000_01040002_01060001-parts")
j = json.loads((base / "parts.json").read_text(encoding="utf-8"))
full = Image.open(base / "full.png").convert("RGBA")
cw, ch = j["cell"]
cols = j["cols"]
total = 0
worst = 0
for cell in j["cells"]:
    stack = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    for slot in cell["order"]:
        sh = Image.open(base / "layers" / (slot + ".png")).convert("RGBA")
        fx = cell["col"] * cw
        fy = cell["row"] * ch
        stack.alpha_composite(sh.crop((fx, fy, fx + cw, fy + ch)))
    fx, fy = cell["col"] * cw, cell["row"] * ch
    ref = full.crop((fx, fy, fx + cw, fy + ch))
    d = ImageChops.difference(stack, ref).convert("L")
    n = sum(1 for p in d.getdata() if p > 8)
    total += n
    worst = max(worst, n)
    if n and cell["action"] == "ladder":
        print("== ladder debug ==")
        # 直接按格内逐 key 重画一遍，和 full 格子比
        direct = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        for slot in cell["order"]:
            sh = Image.open(base / "layers" / (slot + ".png")).convert("RGBA")
            cx = cell["col"] * cw
            cy = cell["row"] * ch
            sub = sh.crop((cx, cy, cx + cw, cy + ch))
            nz = sum(1 for p in sub.convert("L").getdata() if p > 0)
            print(f"  {slot}: nonzero_in_cell={nz}")
            direct.alpha_composite(sub)
        fx = cell["col"] * cw
        fy = cell["row"] * ch
        ref = full.crop((fx, fy, fx + cw, fy + ch))
        d2 = ImageChops.difference(direct, ref).convert("L")
        print("  direct_vs_full diff:", sum(1 for p in d2.getdata() if p > 8))
    if n and "-v" in sys.argv:
        print(cell, "diff_bbox:", d.getbbox())
        pts = [(x, y) for y in range(ch) for x in range(cw) if d.getpixel((x, y)) > 8][:5]
        for (x, y) in pts:
            print("  at", (x, y), "stack:", stack.getpixel((x, y)),
                  "full:", ref.getpixel((x, y)))
print("cells:", len(j["cells"]))
print("total_diff_pixels:", total)
print("worst_cell_diff:", worst)
