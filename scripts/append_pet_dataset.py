from __future__ import annotations
import json, os, shutil, sys, threading, time
from collections import Counter
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
import wztool
BASE=ROOT/'.exports'/'detector_pet_v1'
DATA=BASE/'dataset'
CLASSES=['mob','boss','drop','player','pet']

def monitor(stop,label):
    last=None
    while not stop.wait(10):
        s=wztool.c_yolo_status(); m=(s.get('maps'),s.get('images'),s.get('stage'))
        if m!=last:
            print(f"[{label}] maps={s.get('maps')}/{s.get('total_maps')} images={s.get('images')} stage={s.get('stage')}",flush=True); last=m

def run(maps,root,label,layouts,li_off=0,val_only=False):
    flags={'mob':True,'boss':True,'drop':True,'player':True,'skill_hit':False}
    stop=threading.Event(); t=threading.Thread(target=monitor,args=(stop,label),daemon=True); t.start()
    try:
        wztool._yolo_run(maps,'mod',layouts,[(736,736)],0,flags,root,max_views=2,li_off=li_off,workers=4,auto_zip=False,keepawake=False,val_only=val_only)
    finally:
        stop.set(); t.join(timeout=1)
    s=wztool.c_yolo_status()
    if s.get('error') or not s.get('out'): raise RuntimeError(s)
    print(f"[{label}] failures={len(s.get('failed',[]))} out={s['out']}",flush=True)
    return Path(s['out'])

def link(src,dst):
    dst.parent.mkdir(parents=True,exist_ok=True)
    if dst.exists(): dst.unlink()
    try: os.link(src,dst)
    except OSError: shutil.copy2(src,dst)

def append(run_path,split,prefix,report):
    block={'images':0,'boxes':Counter()}
    for img in sorted((run_path/'images'/split).glob('*.jpg')):
        lab=run_path/'labels'/split/(img.stem+'.txt')
        if not lab.is_file(): continue
        dst_img=DATA/'images'/split/f'{prefix}_{img.name}'
        dst_lab=DATA/'labels'/split/f'{prefix}_{img.stem}.txt'
        link(img,dst_img); link(lab,dst_lab)
        block['images']+=1
        for line in lab.read_text(encoding='utf-8').splitlines():
            p=line.split()
            if p: block['boxes'][CLASSES[int(p[0])]]+=1
    block['boxes']=dict(block['boxes'])
    report['sets'][prefix]={split:block}
    print(f"[append] {prefix}/{split}: {block}",flush=True)

def main():
    report=json.loads((BASE/'dataset_report.json').read_text(encoding='utf-8'))
    train_source=Path(report['new_sources']['train'])
    maps=sorted({p.stem.split('_')[0] for p in (train_source/'images'/'train').glob('*.jpg')})
    if len(maps)<20: raise RuntimeError(f'too few known-good maps: {len(maps)}')
    print(f'[known-good] {len(maps)} maps',flush=True)
    extra=run(maps,BASE/'source_extra','extra-train',4)
    val_maps=maps[::max(1,len(maps)//8)][:8]
    extra_val=run(val_maps,BASE/'source_extra_val','extra-val',2,li_off=wztool._Y_VAL_LI_OFF+100,val_only=True)
    append(extra, 'train','ext',report)
    append(extra_val,'val','extval',report)
    report.setdefault('extra_sources',{})['train']=str(extra)
    report['extra_sources']['val']=str(extra_val)
    (BASE/'dataset_report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('[done]',DATA,flush=True)
if __name__=='__main__': main()
