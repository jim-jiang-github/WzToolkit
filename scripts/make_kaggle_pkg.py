# -*- coding: utf-8 -*-
"""把合并后的 YOLO 数据集打包成 Kaggle 上传目录（单个 zip，notebook 端解压）。

用法: python make_kaggle_pkg.py <merged_run_dir> [--slug wztool-map-yolo-v1]
产出: .exports/kaggle-pkg/<slug>/images_labels.zip + dataset-metadata.json（push_dataset.py 写）
"""
import json
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / ".exports" / "kaggle-pkg"

argv = sys.argv[1:]
run = Path(argv[0]).resolve()
slug = argv[argv.index("--slug") + 1] if "--slug" in argv else "wztool-map-yolo-v1"
user = argv[argv.index("--user") + 1] if "--user" in argv else "pancakesman"

need = ["images", "labels", "dataset.yaml", "classes.txt", "annotations.jsonl"]
for n in need:
    if not (run / n).exists():
        raise SystemExit(f"缺 {n} —— 用 scripts/yolo_merge_runs.py 合并先")

out = PKG / slug
out.mkdir(parents=True, exist_ok=True)
zp = out / "images_labels.zip"
if zp.exists():
    zp.unlink()

n_files = 0
t0 = time.time()
with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
    for name in need:
        p = run / name
        if p.is_file():
            z.write(p, name)
            n_files += 1
        else:
            for f in sorted(p.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(run).as_posix())
                    n_files += 1
                    if n_files % 4000 == 0:
                        print(f"  {n_files} files... {time.time()-t0:.0f}s", flush=True)
print(f"zip: {zp}（{n_files} 文件, {zp.stat().st_size/1e9:.2f}GB, {time.time()-t0:.0f}s）")

meta = {"title": slug, "id": f"{user}/{slug}",
        "licenses": [{"name": "CC0-1.0"}], "isPrivate": True}
(out / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
print("metadata:", out / "dataset-metadata.json")
print(f"下一步: kaggle datasets create -p {out}")
