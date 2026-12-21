from __future__ import annotations
import json, shutil
from pathlib import Path
from PIL import Image, ImageDraw
from ultralytics import YOLO
ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT/'.exports'/'detector_pet_v1'; DATA=BASE/'dataset'; MODEL=BASE/'pet_detector_v1_best.pt'
model=YOLO(str(MODEL))
metrics=model.val(data=str(DATA/'dataset.yaml'),imgsz=512,conf=0.001,iou=0.7,device='cpu',plots=True,project=str(BASE/'evaluation'),name='val512',exist_ok=True)
per=[]
for i in metrics.box.ap_class_index:
    idx=int(i); per.append({'class':model.names[idx],'precision':float(metrics.box.p[idx]),'recall':float(metrics.box.r[idx]),'map50':float(metrics.box.ap50[idx]),'map50_95':float(metrics.box.ap[idx])})
neg_images=sorted((DATA/'images'/'val').glob('oldval_*.jpg'))
counts={}
for conf in (0.10,0.15,0.20,0.25,0.35,0.50):
    total=0; hit=0
    for p in neg_images:
        r=model.predict(str(p),imgsz=512,conf=conf,device='cpu',verbose=False,max_det=300)[0]
        n=sum(1 for c in r.boxes.cls.tolist() if int(c)==4); total+=n; hit+=int(n>0)
    counts[str(conf)]={'pet_boxes':total,'images_with_pet_fp':hit,'images':len(neg_images)}
# Contact sheet at production scale.
pos=[]
for lab in sorted((DATA/'labels'/'val').glob('*.txt')):
    if any(x.startswith('4 ') for x in lab.read_text(encoding='utf-8').splitlines()): pos.append(DATA/'images'/'val'/(lab.stem+'.jpg'))
thumbs=[]
for p in pos[:9]:
    r=model.predict(str(p),imgsz=512,conf=0.2,device='cpu',verbose=False,max_det=300)[0]
    im=Image.open(p).convert('RGB'); dr=ImageDraw.Draw(im)
    for line in (DATA/'labels'/'val'/(p.stem+'.txt')).read_text(encoding='utf-8').splitlines():
        q=line.split()
        if len(q)==5 and int(q[0])==4:
            x,y,w,h=map(float,q[1:]); dr.rectangle(((x-w/2)*im.width,(y-h/2)*im.height,(x+w/2)*im.width,(y+h/2)*im.height),outline=(0,255,80),width=3)
    for b in r.boxes:
        if int(b.cls[0])==4:
            x1,y1,x2,y2=map(float,b.xyxy[0]); dr.rectangle((x1,y1,x2,y2),outline=(255,50,220),width=3)
    dr.text((6,6),'green=GT  magenta=pet prediction',fill='white',stroke_width=1,stroke_fill='black')
    im.thumbnail((360,360)); c=Image.new('RGB',(360,360),(18,18,18)); c.paste(im,((360-im.width)//2,(360-im.height)//2)); thumbs.append(c)
sheet=Image.new('RGB',(1080,1080),(12,12,12))
for i,im in enumerate(thumbs): sheet.paste(im,((i%3)*360,(i//3)*360))
sheet.save(BASE/'pet_val_predictions_512.jpg',quality=94)
summary={'model':str(MODEL),'imgsz':512,'overall':{k:float(v) for k,v in metrics.results_dict.items()},'per_class':per,'no_pet_negative_test':counts}
(BASE/'evaluation_summary_512.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(summary,ensure_ascii=False,indent=2))
