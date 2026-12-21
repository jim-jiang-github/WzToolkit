import json
from collections import Counter, defaultdict
from pathlib import Path
p=Path('.exports/yolo/20261127-081036/annotations.jsonl')
counts=Counter()
with p.open(encoding='utf-8') as f:
    for line in f:
        if '"map"' not in line:
            continue
        try: row=json.loads(line)
        except Exception: continue
        counts[str(row.get('map',''))]+=1
print('maps',len(counts))
print('quartiles',sorted(counts.values())[len(counts)//4],sorted(counts.values())[len(counts)//2],sorted(counts.values())[3*len(counts)//4])
print('top',counts.most_common(30))
print('ge20',sum(v>=20 for v in counts.values()),'ge50',sum(v>=50 for v in counts.values()),'ge100',sum(v>=100 for v in counts.values()))
