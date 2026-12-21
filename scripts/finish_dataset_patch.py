from pathlib import Path
p = Path('scripts/build_pet_detector_dataset.py')
s = p.read_text(encoding='utf-8')
old = '''    chosen = []
    seen = set()
    for bucket in ("player_negative", "boss", "drop", "general"):
        for item in ranked[bucket]:
            if item["annotation"]["file"] in seen:
                continue
            chosen.append(item)
            seen.add(item["annotation"]["file"])
            if sum(1 for x in chosen if x["bucket"] == bucket) >= wanted[bucket]:
                break
    # Attach bucket labels after selection for reporting.
'''
new = '''    # Attach bucket labels after selection for reporting.
'''
if old not in s:
    raise SystemExit('old selection block not found')
s = s.replace(old, new, 1)
old2 = '''    parser.add_argument("--train-maps", type=int, default=150)
    parser.add_argument("--val-maps", type=int, default=40)
    args = parser.parse_args()
    FINAL_ROOT.mkdir(parents=True, exist_ok=True)
    if DATASET.exists():
        raise SystemExit(f"Refusing to overwrite existing dataset: {DATASET}")

    train_maps, val_maps = pick_maps(args.train_maps, args.val_maps)
    print(f"[maps] train={len(train_maps)} val={len(val_maps)}", flush=True)
    new_train = run_export(train_maps, FINAL_ROOT / "source_new", "new-train")
    new_val = run_export(val_maps, FINAL_ROOT / "source_new_val", "new-val",
                         li_off=wztool._Y_VAL_LI_OFF, val_only=True)
'''
new2 = '''    parser.add_argument("--train-maps", type=int, default=150)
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
'''
if old2 not in s:
    raise SystemExit('main block not found')
s = s.replace(old2, new2, 1)
p.write_text(s, encoding='utf-8')
