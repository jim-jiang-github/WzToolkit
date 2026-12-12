from PIL import Image

gif = Image.open(r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/two-frame.gif')
print('frames:', getattr(gif, 'n_frames', 1), 'size:', gif.size)
for i in range(gif.n_frames):
    gif.seek(i)
    gif.convert('RGBA').save(r'C:/Users/JimJiang/Documents/GitHub/WzToolkit/sprite-output/gif-frame-' + str(i) + '.png')
print('frames extracted')
