from pathlib import Path
from ultralytics import YOLO
import json
ROOT=Path(__file__).resolve().parents[1]; D=ROOT/'.exports/detector_pet_v1/dataset'; NEW=ROOT/'.exports/detector_pet_v1/pet_detector_v1_best.pt'; OLD=ROOT.parent/'MapleStoryFarm/models/best.pt'
def iou(a,b):
    ix=max(0,min(a[2],b[2])-max(a[0],b[0])); iy=max(0,min(a[3],b[3])-max(a[1],b[1])); inter=ix*iy; aa=max(0,a[2]-a[0])*max(0,a[3]-a[1]); bb=max(0,b[2]-b[0])*max(0,b[3]-b[1]); return inter/(aa+bb-inter+1e-9)
items=[]
for lab in sorted((D/'labels/val').glob('*.txt')):
    gts=[]
    for line in lab.read_text(encoding='utf-8').splitlines():
        p=line.split()
        if len(p)==5 and int(p[0])==4:
            c,x,y,w,h=p[0],*map(float,p[1:]); gts.append([(x-w/2)*736,(y-h/2)*736,(x+w/2)*736,(y+h/2)*736])
    if gts: items.append((D/'images/val'/(lab.stem+'.jpg'),gts))
def run(model,imgsz,pet_th=0.4,mob_th=0.25):
    n_pet=n_mob=total=0
    for path,gts in items:
        r=model.predict(str(path),imgsz=imgsz,conf=0.05,device='cpu',verbose=False,max_det=300)[0]
        pets=[]; mobs=[]
        for b in r.boxes:
            c=int(b.cls[0]); conf=float(b.conf[0]); box=list(map(float,b.xyxy[0]))
            if c==4 and conf>=pet_th: pets.append(box)
            if c==0 and conf>=mob_th: mobs.append(box)
        for g in gts:
            total+=1; n_pet+=int(any(iou(g,b)>=.5 for b in pets)); n_mob+=int(any(iou(g,b)>=.5 for b in mobs))
    return {'pet_gt':total,'recognized_as_pet':n_pet,'pet_recall':n_pet/total,
            'recognized_as_mob':n_mob,'mob_confusion_rate':n_mob/total,
            'pet_threshold':pet_th,'mob_threshold':mob_th}
old=YOLO(str(OLD)); new=YOLO(str(NEW))
res={'old_736':run(old,736),'old_512':run(old,512),'new_512':run(new,512)}
(ROOT/'.exports/detector_pet_v1/confusion_comparison.json').write_text(json.dumps(res,indent=2),encoding='utf-8')
print(json.dumps(res,indent=2))
