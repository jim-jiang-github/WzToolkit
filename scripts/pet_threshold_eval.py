from pathlib import Path
from ultralytics import YOLO
import json, math
ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'.exports/detector_pet_v1/dataset'; M=ROOT/'.exports/detector_pet_v1/pet_detector_v1_best.pt'
model=YOLO(str(M))
def iou(a,b):
    ix=max(0,min(a[2],b[2])-max(a[0],b[0])); iy=max(0,min(a[3],b[3])-max(a[1],b[1])); inter=ix*iy
    aa=max(0,a[2]-a[0])*max(0,a[3]-a[1]); bb=max(0,b[2]-b[0])*max(0,b[3]-b[1]); return inter/(aa+bb-inter+1e-9)
rows=[]
for lab in sorted((DATA/'labels/val').glob('*.txt')):
    g=[]
    for line in lab.read_text(encoding='utf-8').splitlines():
        p=line.split()
        if len(p)==5 and int(p[0])==4:
            c,x,y,w,h=p[0],*map(float,p[1:]); g.append([(x-w/2)*736,(y-h/2)*736,(x+w/2)*736,(y+h/2)*736])
    if not g: continue
    img=DATA/'images/val'/(lab.stem+'.jpg')
    r=model.predict(str(img),imgsz=512,conf=0.01,device='cpu',verbose=False,max_det=300)[0]
    preds=[]
    for b in r.boxes:
        if int(b.cls[0])==4:
            # scale coords back to 736 via image width ratio
            scale=736/img.width if False else 1.0
            preds.append([*map(float,b.xyxy[0]),float(b.conf[0])])
    rows.append((g,preds))
# predictions are already in original image coordinates (736)
out={}
for th in (0.1,0.2,0.25,0.3,0.35,0.4,0.5):
    tp=fp=fn=0
    for g,ps in rows:
        ps=[q for q in ps if q[4]>=th]; used=set()
        for q in ps:
            best=-1; bi=-1
            for i,z in enumerate(g):
                if i in used: continue
                v=iou(q[:4],z)
                if v>best: best=v; bi=i
            if best>=0.5: tp+=1; used.add(bi)
            else: fp+=1
        fn+=len(g)-len(used)
    out[str(th)]={'tp':tp,'fp':fp,'fn':fn,'precision':tp/(tp+fp+1e-9),'recall':tp/(tp+fn+1e-9)}
print(json.dumps(out,indent=2))
