# -*- coding: utf-8 -*-
"""Build the compact monster species index used by MapleStoryFarm.

Inputs are the offline exports from WzToolkit:
  .exports/mob_features/features.npy + metadata.jsonl
  .exports/map_species_candidates.json (or mob_map_candidates.json)
  .exports/mobs_current_list.json

Output is a small resource directory:
  models/monster_species/catalog.json
  models/monster_species/prototypes.npy
  models/monster_species/manifest.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FEATURES = ROOT / ".exports" / "mob_features"
DEFAULT_CANDIDATES = ROOT / ".exports" / "map_species_candidates.json"
DEFAULT_FALLBACK_CANDIDATES = ROOT / ".exports" / "mob_map_candidates.json"
DEFAULT_MOBS = ROOT / ".exports" / "mobs_current_list.json"
DEFAULT_OUTPUT = ROOT.parent / "MapleStoryFarm" / "models" / "monster_species"
DEFAULT_OVERRIDES = DEFAULT_OUTPUT / "map_overrides.json"
INDEX_VERSION = 1


def read_json(path: Path):
    with path.open("r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def normalize_map_id(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return text.zfill(9) if text.isdigit() else text


def normalize_mob_id(value) -> str:
    return str(value or "").strip()


def load_map_overrides(path: Path) -> dict:
    """Read curated current-client candidates that supersede stale WZ rows."""
    if not path.is_file():
        return {}
    try:
        doc = read_json(path)
    except Exception:                        # noqa: BLE001 - optional source
        return {}
    raw_maps = doc.get("maps") if isinstance(doc, dict) else doc
    if not isinstance(raw_maps, dict):
        return {}
    out = {}
    for raw_map_id, raw_ids in raw_maps.items():
        map_id = normalize_map_id(raw_map_id)
        if not map_id or not isinstance(raw_ids, list):
            continue
        rows = []
        for value in raw_ids:
            if isinstance(value, dict):
                value = value.get("id") or value.get("mob_id")
            mob_id = normalize_mob_id(value)
            if mob_id and mob_id not in rows:
                rows.append(mob_id)
        out[map_id] = rows
    return out


def load_life_rows() -> list:
    """Read WZ life spawn table through WzToolkit's own index."""
    sys.path.insert(0, str(ROOT / "src"))
    try:
        import wztool
        return wztool.c_mobmaps().get("maps", [])
    except Exception as exc:                     # noqa: BLE001 - optional source
        print(f"warning: life candidates unavailable: {exc}", file=sys.stderr)
        return []


def load_life_candidates(rows=None) -> dict:
    if rows is None:
        rows = load_life_rows()
    out = {}
    for row in rows:
        map_id = normalize_map_id(row.get("id"))
        if not map_id:
            continue
        out[map_id] = [{"id": str(item)} for item in row.get("mobs", [])]
    return out


def load_local_map_names(directory: Path) -> dict:
    """Read map names from MapleStoryFarm's imported mapdata annotations."""
    names = {}
    if not directory.is_dir():
        return names
    for child in directory.iterdir():
        annotation = child / "annotations.json"
        if not annotation.is_file():
            continue
        try:
            doc = read_json(annotation)
        except Exception:                        # noqa: BLE001 - one bad map is skippable
            continue
        map_id = normalize_map_id(doc.get("map_id") or child.name)
        name = str(doc.get("name") or "").strip()
        if map_id and name:
            names.setdefault(map_id, name)
    return names


def build_local_aliases(mapdata_dirs, life_rows, all_candidates) -> dict:
    """Map current-client map IDs to same-named WZ life maps when IDs changed."""
    life_by_name = defaultdict(list)
    for row in life_rows:
        map_id = normalize_map_id(row.get("id"))
        name = str(row.get("name") or "").strip()
        if not map_id or not name:
            continue
        life_by_name[name].append((map_id, list(row.get("mobs") or [])))

    aliases = {}
    for directory in mapdata_dirs:
        for map_id, name in load_local_map_names(directory).items():
            if map_id in all_candidates or map_id in aliases:
                continue
            hits = life_by_name.get(name) or []
            if not hits:
                continue
            aliases[map_id] = [source_id for source_id, _ in hits]
            bucket = all_candidates.setdefault(map_id, [])
            for _, mobs in hits:
                for mob_id in mobs:
                    row = {"id": str(mob_id)}
                    if row not in bucket:
                        bucket.append(row)
    return aliases


def resolve_visual(mob_id: str, mobs: dict, prototypes: dict) -> str:
    """Follow WZ info/link chains to the first id that has image features."""
    seen = set()
    chain = []
    cur = mob_id
    while cur and cur not in seen:
        seen.add(cur)
        chain.append(cur)
        info = mobs.get(cur) or {}
        nxt = normalize_mob_id(info.get("link"))
        if not nxt or nxt == cur:
            break
        cur = nxt
    for candidate in chain:
        if candidate in prototypes:
            return candidate
    return chain[-1] if chain else mob_id


def build(args) -> int:
    manifest = read_json(args.features / "manifest.json")
    dim = int(manifest["dim"])
    method = str(manifest.get("method") or "")
    features = np.load(args.features / "features.npy", mmap_mode="r")
    if features.shape[1] != dim:
        raise SystemExit(f"feature dim mismatch: manifest={dim}, npy={features.shape[1]}")

    sums = defaultdict(lambda: np.zeros(dim, dtype=np.float64))
    counts = defaultdict(int)
    names = {}
    with (args.features / "metadata.jsonl").open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            action = str(row.get("action") or "")
            if action.lower().startswith("die"):
                continue
            mob_id = normalize_mob_id(row.get("mob_id"))
            if not mob_id:
                continue
            index = int(row["index"])
            vec = np.asarray(features[index], dtype=np.float64)
            if not np.isfinite(vec).all():
                continue
            sums[mob_id] += vec
            counts[mob_id] += 1
            if mob_id not in names and row.get("name"):
                names[mob_id] = str(row["name"])
    if not counts:
        raise SystemExit("no usable monster features found")

    ids = sorted(counts, key=lambda value: int(value) if value.isdigit() else value)
    prototypes = {}
    vectors = []
    for mob_id in ids:
        vec = sums[mob_id] / max(1, counts[mob_id])
        norm = float(np.linalg.norm(vec))
        if norm > 0:
            vec /= norm
        vec = vec.astype(np.float32)
        prototypes[mob_id] = len(vectors)
        vectors.append(vec)
    prototype_matrix = np.stack(vectors)

    mob_doc = {}
    for item in read_json(args.mobs).get("mobs", []):
        mob_id = normalize_mob_id(item.get("id"))
        if mob_id:
            mob_doc[mob_id] = item

    candidates_path = args.candidates
    if not candidates_path.exists() and args.fallback.exists():
        candidates_path = args.fallback
    candidate_doc = read_json(candidates_path)
    life_rows = load_life_rows()
    life_candidates = load_life_candidates(life_rows)
    all_candidates = {map_id: list(rows)
                      for map_id, rows in life_candidates.items()}
    for raw_map_id, rows in (candidate_doc.get("maps") or {}).items():
        map_id = normalize_map_id(raw_map_id)
        all_candidates.setdefault(map_id, []).extend(rows or [])
    mapdata_dirs = list(args.mapdata or [])
    if not mapdata_dirs:
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            mapdata_dirs.append(Path(appdata) / "MapleStoryFarm" / "resources" / "mapdata")
        mapdata_dirs.append(ROOT.parent / "MapleStoryFarm" / "mapdata")
    mapdata_dirs = [directory for directory in mapdata_dirs if directory.is_dir()]
    map_aliases = build_local_aliases(mapdata_dirs, life_rows, all_candidates)

    aliases = {}
    maps = {}
    for map_id, rows in all_candidates.items():
        selected = []
        for row in rows or []:
            if isinstance(row, dict):
                raw_id = row.get("id") or row.get("mob_id") or row.get("monster_id")
            else:
                raw_id = row
            mob_id = normalize_mob_id(raw_id)
            if not mob_id:
                continue
            visual = resolve_visual(mob_id, mob_doc, prototypes)
            aliases[mob_id] = visual
            if visual in prototypes and visual not in selected:
                selected.append(visual)
        if selected:
            maps[map_id] = sorted(
                selected, key=lambda value: int(value) if value.isdigit() else value)

    overrides = load_map_overrides(args.overrides)
    for map_id, rows in overrides.items():
        selected = []
        for value in rows:
            visual = resolve_visual(value, mob_doc, prototypes)
            if visual in prototypes and visual not in selected:
                selected.append(visual)
        if selected:
            maps[map_id] = selected
        else:
            maps.pop(map_id, None)

    mobs = {}
    for mob_id in ids:
        info = mob_doc.get(mob_id) or {}
        visual = resolve_visual(mob_id, mob_doc, prototypes)
        mobs[mob_id] = {
            "name": str(info.get("name") or names.get(mob_id) or ""),
            "raw": str(info.get("raw") or ""),
            "visual_id": visual,
            "tier": str(info.get("tier") or "normal"),
            "boss": int(info.get("boss") or 0),
            "frames": int(counts[mob_id]),
        }

    catalog = {
        "version": INDEX_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "feature": {"method": method, "dim": dim, "size": 64},
        "source": {
            "features": str(args.features),
            "candidates": str(candidates_path),
            "life_maps": len(life_candidates),
            "mapdata_dirs": [str(directory) for directory in mapdata_dirs],
            "mobs": str(args.mobs),
        },
        "map_aliases": map_aliases,
        "mob_order": ids,
        "aliases": aliases,
        "maps": maps,
        "mobs": mobs,
    }

    args.output.mkdir(parents=True, exist_ok=True)
    proto_tmp = args.output / "prototypes.npy.tmp"
    catalog_tmp = args.output / "catalog.json.tmp"
    with proto_tmp.open("wb") as fh:
        np.save(fh, prototype_matrix, allow_pickle=False)
    catalog_tmp.write_text(
        json.dumps(catalog, ensure_ascii=False, indent=1), encoding="utf-8")

    proto_path = args.output / "prototypes.npy"
    catalog_path = args.output / "catalog.json"
    proto_tmp.replace(proto_path)
    catalog_tmp.replace(catalog_path)

    digest = hashlib.sha256()
    with proto_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    (args.output / "manifest.json").write_text(json.dumps({
        "version": INDEX_VERSION,
        "kind": "monster species index",
        "created_at": catalog["created_at"],
        "method": method,
        "dim": dim,
        "mobs": len(ids),
        "maps": len(maps),
        "prototypes_sha256": digest.hexdigest(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"output: {args.output}")
    print(f"prototypes: {len(ids)} x {dim}")
    print(f"maps: {len(maps)}  aliases: {len(aliases)}  map_aliases: {len(map_aliases)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--features", type=Path, default=DEFAULT_FEATURES)
    parser.add_argument("--candidates", type=Path, default=DEFAULT_CANDIDATES)
    parser.add_argument("--fallback", type=Path, default=DEFAULT_FALLBACK_CANDIDATES)
    parser.add_argument("--mobs", type=Path, default=DEFAULT_MOBS)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--overrides", type=Path, default=DEFAULT_OVERRIDES)
    parser.add_argument("--mapdata", type=Path, action="append", default=None,
                        help="MapleStoryFarm mapdata directory; repeatable")
    return build(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())

