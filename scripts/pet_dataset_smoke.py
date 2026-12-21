from pathlib import Path
import wztool
out = Path('.exports/detector_pet_smoke').resolve()
flags = {'mob': True, 'boss': True, 'drop': True, 'player': True, 'skill_hit': False}
wztool._yolo_run(['100010100'], 'mod', 1, [(736, 736)], 0, flags, out,
                 max_views=1, workers=1, auto_zip=False, keepawake=False)
print(wztool.c_yolo_status())
