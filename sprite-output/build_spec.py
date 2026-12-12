import json

W, H = 44, 52
grid = [['.'] * W for _ in range(H)]

def rect(y0, y1, x0, x1, ch):
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            grid[y][x] = ch

def row(y, x0, x1, ch):
    rect(y, y, x0, x1, ch)

# head: cols 11..32, rows 2..21, rounder silhouette
row(2, 14, 29, 's')
row(3, 12, 31, 's')
for y in range(4, 20):
    row(y, 11, 32, 's')
row(20, 12, 31, 's')
row(21, 14, 29, 's')
for y in range(5, 21):
    row(y, 31, 32, 'd')
row(21, 14, 29, 'd')
row(20, 32, 32, 'd')
rect(12, 14, 10, 10, 's')
row(14, 10, 10, 'd')

eye = ['.eee.', 'weeee', 'eeeee', 'eeeee', '.eee.']
for i, er in enumerate(eye):
    y = 8 + i
    for j, ch in enumerate(er):
        if ch != '.':
            grid[y][14 + j] = ch
            grid[y][22 + j] = ch

row(17, 20, 22, 'm')

rect(22, 23, 19, 25, 's')
row(23, 22, 25, 'd')

row(24, 16, 28, 't')
row(25, 15, 29, 't')
for y in range(26, 33):
    row(y, 14, 30, 't')
for y in range(26, 33):
    row(y, 29, 30, 'T')
row(32, 14, 30, 'T')

rect(24, 26, 10, 12, 't')
rect(27, 33, 10, 12, 's')
row(33, 10, 12, 'd')
rect(24, 26, 32, 34, 't')
rect(27, 33, 32, 34, 's')
row(33, 32, 34, 'd')

rect(33, 36, 15, 29, 'p')
row(33, 15, 29, 'P')
row(37, 15, 21, 'p')
row(37, 24, 29, 'p')
for y in range(33, 38):
    row(y, 28, 29, 'P')

rect(38, 45, 16, 20, 's')
rect(38, 45, 25, 29, 's')
for y in range(38, 46):
    grid[y][20] = 'd'
    grid[y][29] = 'd'

rect(46, 46, 16, 21, 's')
rect(46, 46, 24, 30, 's')
rect(47, 47, 17, 20, 's')
rect(47, 47, 25, 28, 's')
row(47, 17, 20, 'd')
row(47, 25, 28, 'd')

rows = [''.join(r) for r in grid]

spec = {
    "schema": "codeart2d.pixelspec.v1",
    "name": "chibi-base",
    "canvas": [W, H],
    "anchor_px": [22, 48],
    "palette": {
        "k": "#2b2333", "s": "#f7c9a2", "d": "#e0a377", "e": "#35294d",
        "w": "#ffffff", "m": "#c26a5c", "t": "#5fa8d3", "T": "#3f7fae",
        "p": "#5a6272", "P": "#3e4453"
    },
    "outline": {"mode": "solid", "color": "k"},
    "layers": [{"name": "figure", "origin": [0, 0], "rows": rows}]
}

with open(r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/chibi-base.pixelspec.json', 'w', encoding='utf-8') as f:
    json.dump(spec, f, indent=1)
print('spec written')