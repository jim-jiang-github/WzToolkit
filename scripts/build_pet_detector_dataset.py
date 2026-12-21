from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import os
import random
import shutil
import sys
import threading
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import wztool  # noqa: E402

EXPORTS = ROOT / ".exports"
OLD_YOLO = EXPORTS / "yolo" / "20261127-081036"
FINAL_ROOT = EXPORTS / "detector_pet_v1"
DATASET = FINAL_ROOT / "dataset"
CLASSES = ["mob", "boss", "drop", "player", "pet"]


def pick_maps(train_maps: int, val_maps: int) -> tuple[list[str], list[str]]:
    source = json.loads((EXPORTS / "map_species_candidates.json").read_text(encoding="utf-8"))
    rows = []
    for map_id, species in source["maps"].items():
        ids = tuple(sorted({str(x.get("id", "")) for x in species if x.get("id")}))
        if map_id.isdigit() and ids:
            rows.append((map_id, ids))
    rng = random.Random(20261212)
    rng.shuffle(rows)
    rows.sort(key=lambda row: (len(row[1]) > 2, len(row[1])))

    selected: list[str] = []
    used_species: set[str] = set()
    selected_set: set[str] = set()
    for map_id, ids in rows:
        if set(ids).isdisjoint(used_species):
            selected.append(map_id)
            selected_set.add(map_id)
            used_species.update(ids)
            if len(selected) >= train_maps + val_maps:
                break
    if len(selected) < train_maps + val_maps:
        for map_id, _ids in rows:
            if map_id not in selected_set:
                selected.append(map_id)
                selected_set.add(map_id)
                if len(selected) >= train_maps + val_maps:
                    break
    if len(selected) < train_maps + val_maps:
        raise RuntimeError("Not enough distinct map candidates")
    return selected[:train_maps], selected[train_maps:train_maps + val_maps]


def monitor_job(stop: threading.Event, label: str) -> None:
    last = None
    while not stop.wait(10):
        status = wztool.c_yolo_status()
        marker = (status.get("maps"), status.get("images"), status.get("stage"))
        if marker != last:
            print(
                f"[{label}] maps={status.get('maps')}/{status.get('total_maps')} "
                f"images={status.get('images')} stage={status.get('stage')}",
                flush=True,
            )
            last = marker


def run_export(maps: list[str], out_root: Path, label: str, li_off: int = 0,
               val_only: bool = False) -> Path:
    flags = {"mob": True, "boss": True, "drop": True, "player": True, "skill_hit": False}
    stop = threading.Event()
    watcher = threading.Thread(target=monitor_job, args=(stop, label), daemon=True)
    watcher.start()
    try:
        wztool._yolo_run(
            maps, "mod", 1, [(736, 736)], 0, flags, out_root,
            max_views=2, li_off=li_off, workers=4, auto_zip=False,
            keepawake=False, val_only=val_only,
        )
    finally:
        stop.set()
        watcher.join(timeout=1)
    status = wztool.c_yolo_status()
    if status.get("error") or not status.get("out"):
        raise RuntimeError(f"{label} export failed: {status.get('error') or status}")
    if status.get("failed"):
        print(f"[{label}] tolerated map failures: {len(status['failed'])}", flush=True)
    return Path(status["out"])


def hardlink_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def score_name(path: str) -> int:
    return int.from_bytes(hashlib.sha256(path.encode("utf-8")).digest()[:8], "big")


def select_old_samples() -> dict[str, list[dict]]:
    buckets: dict[str, list[tuple[int, dict]]] = {
        "general": [], "player_negative": [], "boss": [], "drop": [],
    }
    caps = {"general": 320, "player_negative": 240, "boss": 100, "drop": 100}
    ann_path = OLD_YOLO / "annotations.jsonl"
    total = 0
    with ann_path.open("r", encoding="utf-8") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            total += 1
            boxes = row.get("boxes") or []
            if not boxes:
                continue
            file_name = str(row.get("file") or "")
            label_path = OLD_YOLO / file_name.replace("images/", "labels/").replace(".jpg", ".txt")
            image_path = OLD_YOLO / file_name
            if not image_path.is_file() or not label_path.is_file():
                continue
            item = {"annotation": row, "image": image_path, "label": label_path,
                    "score": score_name(file_name)}
            classes = {int(b.get("c", -1)) for b in boxes}
            targets = ["general"]
            if 3 in classes:
                targets.append("player_negative")
            if 1 in classes:
                targets.append("boss")
            if 2 in classes:
                targets.append("drop")
            for bucket in targets:
                heap = buckets[bucket]
                heapq.heappush(heap, (-item["score"], file_name, item))
                if len(heap) > caps[bucket]:
                    heapq.heappop(heap)
    ranked = {}
    for bucket, heap in buckets.items():
        ranked[bucket] = [entry[2] for entry in sorted(heap, reverse=True)]
    wanted = {"player_negative": 140, "general": 180, "boss": 24, "drop": 24}
    # Attach bucket labels after selection for reporting.
    by_file = {}
    for bucket in ("player_negative", "boss", "drop", "general"):
        for item in ranked[bucket]:
            by_file.setdefault(item["annotation"]["file"], item)
    chosen = []
    seen = set()
    for bucket in ("player_negative", "boss", "drop", "general"):
        count = 0
        for item in ranked[bucket]:
            key = item["annotation"]["file"]
            if key in seen:
                continue
            chosen_item = dict(item)
            chosen_item["bucket"] = bucket
            chosen.append(chosen_item)
            seen.add(key)
            count += 1
            if count >= wanted[bucket]:
                break
    print(f"[samples] scanned={total} selected={len(chosen)}", flush=True)
    return {"selected": chosen, "scanned": total}


def add_file_set(src_images: Path, src_labels: Path, split: str, prefix: str,
                 report: dict) -> list[dict]:
    selected = []
    for image in sorted(src_images.glob("*.jpg")):
        label = src_labels / f"{image.stem}.txt"
        if not label.is_file():
            continue
        boxes = []
        valid = True
        for line in label.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) != 5:
                continue
            c = int(parts[0])
            vals = [float(x) for x in parts[1:]]
            if c < 0 or c >= len(CLASSES) or any(x < -0.001 or x > 1.001 for x in vals):
                valid = False
                break
            boxes.append((c, *vals))
        if not valid:
            continue
        dst_name = f"{prefix}_{image.name}"
        dst_image = DATASET / "images" / split / dst_name
        dst_label = DATASET / "labels" / split / f"{prefix}_{image.stem}.txt"
        hardlink_or_copy(image, dst_image)
        hardlink_or_copy(label, dst_label)
        class_counts = Counter(c for c, *_ in boxes)
        report["sets"][prefix][split]["images"] += 1
        for name, count in class_counts.items():
            report["sets"][prefix][split]["boxes"][CLASSES[name]] += count
        selected.append({"source": str(image), "target": str(dst_image),
                         "classes": class_counts})
    return selected


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--train-maps", type=int, default=150)
    parser.add_argument("--val-maps", type=int, default=40)
    parser.add_argument("--reuse-sources", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    FINAL_ROOT.mkdir(parents=True, exist_ok=True)
    if DATASET.exists():
        if not args.overwrite:
            raise SystemExit(f"Refusing to overwrite existing dataset: {DATASET}")
        if DATASET.resolve().parent != FINAL_ROOT.resolve():
            raise SystemExit(f"Unsafe dataset removal target: {DATASET}")
        shutil.rmtree(DATASET)

    train_maps, val_maps = pick_maps(args.train_maps, args.val_maps)
    print(f"[maps] train={len(train_maps)} val={len(val_maps)}", flush=True)
    if args.reuse_sources:
        def latest_run(root: Path) -> Path:
            runs = sorted((x for x in root.iterdir() if x.is_dir()),
                          key=lambda x: x.name)
            if not runs:
                raise RuntimeError(f"No source run under {root}")
            return runs[-1]
        new_train = latest_run(FINAL_ROOT / "source_new")
        new_val = latest_run(FINAL_ROOT / "source_new_val")
        print(f"[reuse] train={new_train} val={new_val}", flush=True)
    else:
        new_train = run_export(train_maps, FINAL_ROOT / "source_new", "new-train")
        new_val = run_export(val_maps, FINAL_ROOT / "source_new_val", "new-val",
                             li_off=wztool._Y_VAL_LI_OFF, val_only=True)

    report = {
        "classes": CLASSES,
        "maps": {"train": train_maps, "val": val_maps},
        "new_sources": {"train": str(new_train), "val": str(new_val)},
        "sets": {
            "new": {split: {"images": 0, "boxes": Counter()} for split in ("train", "val")},
            "old": {split: {"images": 0, "boxes": Counter()} for split in ("train", "val")},
        },
    }
    for split, run in (("train", new_train), ("val", new_val)):
        add_file_set(run / "images" / split, run / "labels" / split, split, "new", report)

    old = select_old_samples()
    old_train = old["selected"]
    # The old pack has no pet labels. Keep a small independent old slice for validation.
    old_train = old_train[:-32]
    old_val = old["selected"][-32:]
    for split, rows, prefix in (("train", old_train, "old"),
                                ("val", old_val, "oldval")):
        for index, item in enumerate(rows):
            image = item["image"]
            label = item["label"]
            dst_name = f"{prefix}_{index:04d}_{image.name}"
            dst_image = DATASET / "images" / split / dst_name
            dst_label = DATASET / "labels" / split / f"{prefix}_{index:04d}_{image.stem}.txt"
            hardlink_or_copy(image, dst_image)
            hardlink_or_copy(label, dst_label)
            counts = Counter()
            for line in label.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if parts:
                    cls = int(parts[0])
                    if 0 <= cls < 4:
                        counts[cls] += 1
            report["sets"]["old"][split]["images"] += 1
            for name, count in counts.items():
                report["sets"]["old"][split]["boxes"][CLASSES[name]] += count

    for kind in report["sets"].values():
        for split in kind.values():
            split["boxes"] = dict(split["boxes"])
    report["old_scan"] = {"scanned": old["scanned"], "selected_train": len(old_train),
                          "selected_val": len(old_val)}
    (DATASET / "classes.txt").write_text("\n".join(CLASSES) + "\n", encoding="utf-8")
    yaml = (
        f"path: {DATASET.as_posix()}\n"
        "train: images/train\n"
        "val: images/val\n"
        f"nc: {len(CLASSES)}\n"
        f"names: {json.dumps(CLASSES)}\n"
    )
    (DATASET / "dataset.yaml").write_text(yaml, encoding="utf-8")
    (FINAL_ROOT / "dataset_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["sets"], ensure_ascii=False, indent=2), flush=True)
    print(f"[done] {DATASET}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
