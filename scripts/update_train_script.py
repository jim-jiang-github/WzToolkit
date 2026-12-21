from pathlib import Path
p=Path('scripts/train_pet_detector.py')
s=p.read_text(encoding='utf-8')
s=s.replace("    ap.add_argument('--resume',action='store_true')\n", "    ap.add_argument('--resume',action='store_true')\n    ap.add_argument('--weights',default='')\n    ap.add_argument('--lr0',type=float,default=0.0015)\n    ap.add_argument('--mosaic',type=float,default=0.35)\n")
s=s.replace("    if a.resume:\n        model=YOLO(BASE/'train_runs'/a.name/'weights'/'last.pt')\n    else:\n        model=YOLO(str(OLD))\n", "    if a.weights:\n        model=YOLO(a.weights)\n    elif a.resume:\n        model=YOLO(BASE/'train_runs'/a.name/'weights'/'last.pt')\n    else:\n        model=YOLO(str(OLD))\n")
s=s.replace("optimizer='AdamW', lr0=0.0015, lrf=0.01, cos_lr=True,", "optimizer='AdamW', lr0=a.lr0, lrf=0.01, cos_lr=True,")
s=s.replace("freeze=a.freeze, close_mosaic=4, mosaic=0.35, mixup=0.0,", "freeze=a.freeze, close_mosaic=min(4, max(1, a.epochs // 3)), mosaic=a.mosaic, mixup=0.0,")
p.write_text(s,encoding='utf-8')
