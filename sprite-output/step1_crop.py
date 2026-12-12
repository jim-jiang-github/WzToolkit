from PIL import Image

src = r'C:/Users/JimJiang/AppData/Local/Temp/codex-clipboard-ce3cb5e5-e916-4b4b-b153-aa7a39e53811.png'
im = Image.open(src).convert('RGBA')
print('sheet size:', im.size)

big = im.resize((im.width * 6, im.height * 6), Image.NEAREST)
big.save(r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/sheet-6x.png')

fig = im.crop((2, 398, 90, 495))
fig = fig.crop(fig.getbbox())
fig.save(r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/ref-figure.png')
print('saved ref-figure.png', fig.size)
