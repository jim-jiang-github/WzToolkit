from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
os.environ.setdefault('PYTHONUTF8', '1')
import torch
from ultralytics import YOLO
ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'.exports'/'detector_pet_v1'
DATA=BASE/'dataset'/'dataset.yaml'
OLD=ROOT.parent/'MapleStoryFarm'/'models'/'best.pt'

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--epochs',type=int,default=24)
    ap.add_argument('--batch',type=int,default=8)
    ap.add_argument('--imgsz',type=int,default=640)
    ap.add_argument('--freeze',type=int,default=10)
    ap.add_argument('--name',default='pet5_yolo11s_stage1')
    ap.add_argument('--resume',action='store_true')
    ap.add_argument('--weights',default='')
    ap.add_argument('--lr0',type=float,default=0.0015)
    ap.add_argument('--mosaic',type=float,default=0.35)
    a=ap.parse_args()
    torch.set_num_threads(max(1,min(14,os.cpu_count() or 1)))
    print('torch',torch.__version__,'cuda',torch.cuda.is_available(),'threads',torch.get_num_threads(),flush=True)
    if a.weights:
        model=YOLO(a.weights)
    elif a.resume:
        model=YOLO(BASE/'train_runs'/a.name/'weights'/'last.pt')
    else:
        model=YOLO(str(OLD))
        print('initializer classes',model.names,flush=True)
    result=model.train(
        data=str(DATA), epochs=a.epochs, imgsz=a.imgsz, batch=a.batch,
        device='cpu', workers=2, amp=False, cache=False, pretrained=True,
        project=str(BASE/'train_runs'), name=a.name, exist_ok=a.resume,
        optimizer='AdamW', lr0=a.lr0, lrf=0.01, cos_lr=True,
        warmup_epochs=1.0, patience=8, save=True, save_period=1,
        val=True, plots=True, deterministic=True, seed=20261212,
        freeze=a.freeze, close_mosaic=min(4, max(1, a.epochs // 3)), mosaic=a.mosaic, mixup=0.0,
        scale=0.35, translate=0.1, fliplr=0.5,
        hsv_h=0.015, hsv_s=0.5, hsv_v=0.3, verbose=True,
    )
    run=BASE/'train_runs'/a.name
    metrics={}
    try:
        metrics=dict(result.results_dict)
    except Exception:
        pass
    report={'run':str(run),'best':str(run/'weights'/'best.pt'),'last':str(run/'weights'/'last.pt'),
            'epochs':a.epochs,'imgsz':a.imgsz,'batch':a.batch,'freeze':a.freeze,
            'metrics':metrics}
    (run/'training_summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__': main()
