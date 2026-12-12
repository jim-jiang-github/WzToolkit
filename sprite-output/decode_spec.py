import sys

src = r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/spec.hex'
dst = r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/build_spec.py'
data = bytes.fromhex(open(src).read().strip()).decode('utf-8')
open(dst, 'w', encoding='utf-8').write(data)
print('decoded', len(data), 'chars')
