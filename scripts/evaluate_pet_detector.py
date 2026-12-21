from __future__ import annotations
import json, shutil
from pathlib import Path
from collections import Counter
from PIL import Image, ImageDraw
from ultralytics import YOLO
ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'.exports'/'detector_pet_v1'
DATA=BASE/'dataset'
STAGE1=BASE/'train_runs'/'pet5_yolo11s_stage1_512'/'weights'/'best.pt'
FINAL=BASE/'pet_detector_v1_best.pt'
shutil.copy2(STAGE1,FINAL)
model=YOLO(str(FINAL))
metrics=model.val(data=str(DATA/'dataset.yaml'),imgsz=736,conf=0.001,iou=0.7,device='cpu',plots=True,project=str(BASE/'evaluation'),name='val736',exist_ok=True)
names=model.names
per_class=[]
for i in metrics.box.ap_class_index:
    idx=int(i)
    per_class.append({'class':names[idx],'precision':float(metrics.box.p[idx]),'recall':float(metrics.box.r[idx]),'map50':float(metrics.box.ap50[idx]),'map50_95':float(metrics.box.ap[idx])})
# Count pet predictions on held-out no-pet negatives at practical confidence thresholds.
neg_images=sorted((DATA/'images'/'val').glob('oldval_*.jpg'))
counts={}
for conf in (0.05,0.10,0.25,0.50):
    total=0; images_hit=0
    for p in neg_images:
        r=model.predict(str(p),imgsz=736,conf=conf,device='cpu',verbose=False,max_det=300)[0]
        n=sum(1 for c in r.boxes.cls.tolist() if int(c)==4)
        total+=n; images_hit+=int(n>0)
    counts[str(conf)]={'pet_boxes':total,'images_with_pet_fp':images_hit,'images':len(neg_images)}
# Build a predicted/GT contact sheet for pets.
pos_images=[]
for lab in sorted((DATA/'labels'/'val').glob('*.txt')):
    if any(line.startswith('4 ') for line in lab.read_text(encoding='utf-8').splitlines()):
        pos_images.append(DATA/'images'/'val'/(lab.stem+'.jpg'))
thumbs=[]
for p in pos_images[:9]:
    r=model.predict(str(p),imgsz=736,conf=0.20,device='cpu',verbose=False,max_det=300)[0]
    im=Image.open(p).convert('RGB'); draw=ImageDraw.Draw(im)
    lab=DATA/'labels'/'val'/(p.stem+'.txt')
    for line in lab.read_text(encoding='utf-8').splitlines():
        q=line.split()
        if len(q)==5 and int(q[0])==4:
            c,x,y,w,h=q[0],*map(float,q[1:]); draw.rectangle(((x-w/2)*im.width,(y-h/2)*im.height,(x+w/2)*im.width,(y+h/2)*im.height),outline=(0,255,80),width=3)
    for b in r.boxes:
        c=int(b.cls[0]); x1,y1,x2,y2=map(float,b.xyxy[0])
        if c==4: draw.rectangle((x1,y1,x2,y2),outline=(255,50,220),width=3)
    draw.text((6,6),'green=GT  magenta=pet prediction',fill=(255,255,255),stroke_width=1,stroke_fill=(0,0,0))
    im.thumbnail((360,360)); cab=Image.new('RGB',(360,360),(18,18,18)); cab.paste(im,((360-im.width)//2,(360-im.height)//2)); thumbs.append(cab)
sheet=Image.new('RGB',(1080,1080),(12,12,12))
for i,im in enumerate(thumbs): sheet.paste(im,((i%3)*360,(i//3)*360))
sheet.save(BASE/'pet_val_predictions_736.jpg',quality=94)
summary={'model':str(FINAL),'imgsz':736,'overall':{k:float(v) for k,v in metrics.results_dict.items()},'per_class':per_class,'no_pet_negative_test':counts}
(BASE/'evaluation_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(summary,ensure_ascii=False,indent=2))
