# -*- coding: utf-8 -*-
r"""一键导出独立验证集：不走 web 服务，直接调 _yolo_run。

用法（根目录）：
  .pyruntime\python.exe scripts\yolo_export_val.py [--views 8] [--workers 4] [--sample N]

--views N     每布局最多窗口（默认 8；0 = 不限）。339 图 × 8 ≈ 2700 张校对图
--sample N    只导前 N 张图（试跑估时用）
--size WxH    手动指定分辨率（默认自动从最新训练集导出目录的第一张图推断，
              保证与训练集一致，不指定就不会错配）

输出：.exports\yolo-val\<时间戳>\（images/val + labels/val + dataset.yaml +
classes.txt + annotations.jsonl + _preview.jpg + 验证集说明.txt）
布局 seed 从 wztool._Y_VAL_LI_OFF 起，与训练集（li 0..8）绝不重合 → 验证画面
是重新随机摆位/重新采样相机的独立样本，mAP 才可信。
进度每 20s 写 .exports\_runlogs\yolo-val-export.log。
"""
import sys
import json
import time
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / ".pylibs"))

import wztool  # noqa: E402

FLAGS = {"mob": True, "boss": True, "drop": True, "player": True,
         "skill_hit": True, "drop_pile": True}
VIEWS = 8
WORKERS = 4
SAMPLE = 0
SIZE = None

argv = sys.argv[1:]
if "--views" in argv:
    VIEWS = int(argv[argv.index("--views") + 1])
if "--workers" in argv:
    WORKERS = int(argv[argv.index("--workers") + 1])
if "--sample" in argv:
    SAMPLE = int(argv[argv.index("--sample") + 1])
if "--size" in argv:
    SIZE = argv[argv.index("--size") + 1]

rlog = ROOT / ".exports" / "_runlogs"
rlog.mkdir(parents=True, exist_ok=True)
logf = (rlog / "yolo-val-export.log").open("a", encoding="utf-8")


def log(msg: str) -> None:
    line = f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    logf.write(line + "\n")
    logf.flush()


def infer_size():
    """从最新训练集导出目录取一张图，推断分辨率（必须与训练集一致）。"""
    from PIL import Image
    base = wztool.EXPORTS / "yolo"
    for r in sorted((p for p in base.glob("20*") if p.is_dir()), reverse=True):
        d = r / "images" / "train"
        if not d.is_dir():
            continue
        f = next((p for p in d.iterdir() if p.suffix.lower() == ".jpg"), None)
        if f:
            with Image.open(f) as im:
                return im.size, r.name
    return (736, 736), "(默认 736x736)"


if SIZE:
    w, h = (int(x) for x in SIZE.lower().split("x"))
    size, src = (w, h), "(命令行 --size)"
else:
    size, src = infer_size()
log(f"验证集分辨率 {size[0]}x{size[1]} ← {src}")

maps = [str(m["id"]) for m in wztool.c_cls_maps()["maps"] if m.get("mob")]
if SAMPLE:
    maps = maps[:SAMPLE]
out_root = wztool.EXPORTS / "yolo-val"
log(f"怀旧服有怪地图 {len(maps)} 张 | 1 布局 | 每布局 {VIEWS or '不限'} 窗 | "
    f"{WORKERS} 线程 | seed li_off={wztool._Y_VAL_LI_OFF} | out={out_root}")

err = []
t0 = time.time()


def run():
    try:
        wztool._ystop.clear()
        wztool._yolo_run(maps, "cls", 1, [tuple(size)], 0, FLAGS, out_root,
                         None, False, VIEWS, wztool._Y_VAL_LI_OFF, WORKERS,
                         False, True, True)
    except Exception as e:                     # noqa: BLE001
        err.append(str(e))
        log(f"异常退出：{e}")


th = threading.Thread(target=run, daemon=True)
th.start()
last = -1
while th.is_alive():
    time.sleep(20)
    j = wztool.c_yolo_status()
    if j["images"] != last:
        last = j["images"]
        log(f"stage={j['stage']} 完成图 {j['maps']}/{j['total_maps']} "
            f"窗 {j['done']}/{j['total']} 出图 {j['images']} "
            f"框={sum(j['boxes'].values())} 跳过={len(j['failed'])}")
    try:
        (rlog / "yolo-val-status.json").write_text(
            json.dumps({k: v for k, v in j.items() if k != "log"},
                       ensure_ascii=False, default=str), encoding="utf-8")
    except OSError:
        pass

j = wztool.c_yolo_status()
log(f"结束 stage={j['stage']} error={j['error'] or (err[0] if err else '')} "
    f"images={j['images']} out={j['out']} 耗时={time.time() - t0:.0f}s")
if j["failed"]:
    log(f"跳过明细（前 5）：{j['failed'][:5]}")
