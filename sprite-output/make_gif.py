from PIL import Image
import sys

src = r'C:/Users/JimJiang/AppData/Local/Temp/codex-clipboard-be617c52-3913-41c2-81c2-8e52e4685a88.png'
out = r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/two-frame.gif'

im = Image.open(src).convert('RGBA')
print('source:', im.size, im.mode)

w, h = im.size
half = w // 2
frames = [im.crop((0, 0, half, h)), im.crop((half, 0, w, h))]

# Trim each frame to content, then paste both onto one shared canvas so the
# figure does not jitter between frames
boxes = [f.getbbox() for f in frames]
print('content boxes:', boxes)
left = min(b[0] for b in boxes)
top = min(b[1] for b in boxes)
right = max(b[2] for b in boxes)
bottom = max(b[3] for b in boxes)

canvas_frames = []
for f in frames:
    canvas = Image.new('RGBA', (right - left, bottom - top), (0, 0, 0, 0))
    canvas.paste(f, (-left, -top), f)
    canvas_frames.append(canvas)

scale = 4
big = [(c.resize((c.width * scale, c.height * scale), Image.NEAREST)) for c in canvas_frames]
big[0].save(out, save_all=True, append_images=big[1:], loop=0, duration=250, disposal=2)
print('saved', out, big[0].size)
