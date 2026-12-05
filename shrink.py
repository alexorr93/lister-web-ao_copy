import os
from PIL import Image, ImageOps
for f in os.listdir('photos'):
    p=os.path.join('photos',f)
    try:
        im=ImageOps.exif_transpose(Image.open(p)).convert('RGB'); im.thumbnail((420,420)); im.save(p,'JPEG',quality=72)
    except Exception as e:
        print('bad',f,e); os.remove(p)
