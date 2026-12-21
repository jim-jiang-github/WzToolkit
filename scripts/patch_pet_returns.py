from pathlib import Path
p = Path('src/wztool.py')
with p.open('r', encoding='utf-8', newline='') as f:
    s = f.read()
repls = [
(
"        return (base_png if outdir is None else None), []\r\n",
"        base = base_png if outdir is None else None\r\n        return (base, [], []) if with_pet_boxes else (base, [])\r\n",
),
(
"    if not places:\r\n        return im, []\r\n",
"    if not places:\r\n        return (im, [], pet_places) if with_pet_boxes else (im, [])\r\n",
),
(
"    if outdir is None:\r\n        return im, places\r\n    out = outdir / (\"preview_players_nobg.png\" if no_bg else \"preview_players.png\")\r\n    (im if no_bg else im.convert(\"RGB\")).save(out)\r\n    return out, places\r\n",
"    if outdir is None:\r\n        return (im, places, pet_places) if with_pet_boxes else (im, places)\r\n    out = outdir / (\"preview_players_nobg.png\" if no_bg else \"preview_players.png\")\r\n    (im if no_bg else im.convert(\"RGB\")).save(out)\r\n    return (out, places, pet_places) if with_pet_boxes else (out, places)\r\n",
),
]
for old, new in repls:
    if old not in s:
        raise SystemExit('target not found: ' + old[:80])
    s = s.replace(old, new, 1)
with p.open('w', encoding='utf-8', newline='') as f:
    f.write(s)
