from __future__ import annotations
import json
from collections import Counter, defaultdict
from pathlib import Path
from PIL import Image, ImageDraw
ROOT=Path(__file__).resolve().parents[1]
D=ROOT/'.exports'/'detector_pet_v1'/'dataset'
CLASSES=['mob','boss','drop','player','pet']
COLORS={0:(0,255,80),1:(255,80,80),2:(255,220,40),3:(70,160,255),4:(255,70,230)}
summary={'images':{},'boxes':{},'missing_labels':[],'missing_images':[],'invalid_rows':[],'sizes':{}}
pet_samples=[]
for split in ('train','val'):
    imgs=sorted((D/'images'/split).glob('*.*'))
    labs=sorted((D/'labels'/split).glob('*.txt'))
    lab_stems={p.stem for p in labs}; img_stems={p.stem for p in imgs}
    missing_labels=sorted(img_stems-lab_stems); missing_images=sorted(lab_stems-img_stems)
    counts=Counter(); invalid=[]; sizes=Counter()
    for lab in labs:
        for no,line in enumerate(lab.read_text(encoding='utf-8').splitlines(),1):
            parts=line.split()
            if len(parts)!=5:
                invalid.append([str(lab),no,line]); continue
            try:
                c=int(parts[0]); vals=[float(x) for x in parts[1:]]
            except ValueError:
                invalid.append([str(lab),no,line]); continue
            if not (0<=c<5) or any(not (-1e-6<=x<=1.000001) for x in vals):
                invalid.append([str(lab),no,line]); continue
            counts[CLASSES[c]]+=1
            if split=='train' and c==4 and len(pet_samples)<12:
                pet_samples.append((D/'images'/split/(lab.stem+'.jpg'),line))
    for p in imgs:
        try:
            with Image.open(p) as im: sizes[f'{im.width}x{im.height}']+=1
        except Exception: invalid.append([str(p),0,'image-open-failed'])
    summary['images'][split]=len(imgs); summary['boxes'][split]=dict(counts)
    summary['missing_labels']+=missing_labels; summary['missing_images']+=missing_images
    summary['invalid_rows']+=invalid; summary['sizes'][split]=dict(sizes)
summary['classes']=CLASSES
(D.parent/'dataset_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
# Build a labeled contact sheet from pet-positive training images.
thumbs=[]
for img_path, only_line in pet_samples:
    with Image.open(img_path) as src:
        im=src.convert('RGB')
        lab=D/'labels'/'train'/(img_path.stem+'.txt')
        dr=ImageDraw.Draw(im)
        for line in lab.read_text(encoding='utf-8').splitlines():
            p=line.split();
            if len(p)!=5: continue
            c=int(p[0]); x,y,w,h=map(float,p[1:])
            box=((x-w/2)*im.width,(y-h/2)*im.height,(x+w/2)*im.width,(y+h/2)*im.height)
            dr.rectangle(box,outline=COLORS[c],width=max(2,im.width//250))
            if c==4: dr.text((box[0]+2,box[1]+2),'pet',fill=COLORS[4],stroke_width=1,stroke_fill=(0,0,0))
        im.thumbnail((360,360))
        canvas=Image.new('RGB',(360,360),(24,24,24)); canvas.paste(im,((360-im.width)//2,(360-im.height)//2)); thumbs.append(canvas)
sheet=Image.new('RGB',(360*3,360*3),(16,16,16))
for i,im in enumerate(thumbs[:9]): sheet.paste(im,((i%3)*360,(i//3)*360))
sheet.save(D.parent/'pet_samples_labeled.jpg',quality=92)
print(json.dumps(summary,ensure_ascii=False,indent=2))
