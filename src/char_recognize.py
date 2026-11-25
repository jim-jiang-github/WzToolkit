# -*- coding: utf-8 -*-
"""「以图拼人」：从一张人物图反解出一套选装 spec。

逆渲染不可解（部件互相遮挡、层序、锚点），但本项目自带确定性正向渲染器
c_char_render，故走「候选生成 -> 正向渲染 -> 整图比对 -> 坐标下降」搜索。

离线验证（.cache/_probe_match.py / _probe_recall.py）：
  * 标准站姿图在 clean / 2x 缩放 / 顶部遮挡 / 高斯噪声四种扰动下，
    逐 slot 判别 11/11，空起点坐标下降 2 轮收敛 11/11（251 次渲染 31.8s）。
  * 孤立单件贴片做粗筛召回很差（cap 69/120、coat 110/120）——遮挡导致
    局部像素根本不属于该件。所以粗筛只用来把候选缩到 top-K，最终判别
    一律走「完整渲染 -> 整图比对」，绝不拿单件贴片定稿。

候选来源：外观池 500 套（固定 seed 重放 spec）+ 全库按 id 均匀采样补足，
不需要全量 5 万索引，也不需要改 nxchar。
"""
from __future__ import annotations
import base64, io, random, sys, threading, time
from pathlib import Path
import numpy as np
from PIL import Image

CW = CH = 140
CX, CY = 70, 100                     # 标准画布里 body origin（脚底对齐点）
BG = np.array([190., 186., 178.], dtype=np.float32)
BG_T = (190, 186, 178, 255)
ROI = (slice(CY - 82, CY + 12), slice(CX - 44, CX + 44))
H_STD = 78                           # 标准站姿人物高度

# 各部位在标准画布里的经验区域（粗筛取色用；只影响候选排序，不影响定稿）
SLOT_ROI = {
    "hair": (CY - 80, CY - 44, CX - 26, CX + 26),
    "face": (CY - 70, CY - 46, CX - 16, CX + 16),
    "cap": (CY - 84, CY - 44, CX - 28, CX + 28),
    "coat": (CY - 50, CY - 18, CX - 24, CX + 24),
    "pants": (CY - 24, CY + 2, CX - 20, CX + 20),
    "longcoat": (CY - 52, CY + 2, CX - 24, CX + 24),
    "shoes": (CY - 8, CY + 8, CX - 22, CX + 22),
    "glove": (CY - 46, CY - 14, CX - 34, CX + 34),
    "cape": (CY - 56, CY - 10, CX - 38, CX + 38),
    "shield": (CY - 52, CY - 12, CX - 40, CX + 40),
    "weapon": (CY - 58, CY - 8, CX - 44, CX + 44),
}
# 大件先定，小件后定（坐标下降的顺序影响收敛）
ORDER = ["hair", "face", "cap", "coat", "pants", "longcoat",
         "shoes", "glove", "cape", "shield", "weapon"]


def _wz():
    """复用已加载的 wztool 模块对象（作为主脚本运行时它是 __main__）。"""
    m = sys.modules.get("wztool")
    if m is None or not hasattr(m, "c_char_render"):
        m = sys.modules.get("__main__")
    if m is None or not hasattr(m, "c_char_render"):
        import wztool
        m = wztool
    return m


# ------------------------------------------------------------------ 输入归一化
def decode_image(data_url: str) -> Image.Image:
    s = data_url or ""
    if s[:64].find(",") >= 0 and s.lstrip().lower().startswith("data:"):
        s = s.split(",", 1)[1]
    return Image.open(io.BytesIO(base64.b64decode(s))).convert("RGBA")


def _fg_mask(im: Image.Image) -> np.ndarray:
    a = np.asarray(im)
    al = a[..., 3]
    if (al < 250).mean() > 0.20:            # 透明底 / 已抠图：alpha 就是前景
        m = al > 16
    else:                                   # 实拍截图：四角中值当背景色
        rgb = a[..., :3].astype(np.float32)
        h, w = rgb.shape[:2]
        k = max(2, min(h, w) // 12)
        corners = np.concatenate([
            rgb[:k, :k].reshape(-1, 3), rgb[:k, -k:].reshape(-1, 3),
            rgb[-k:, :k].reshape(-1, 3), rgb[-k:, -k:].reshape(-1, 3)])
        bg = np.median(corners, axis=0)
        m = np.abs(rgb - bg).max(axis=2) > 24
    try:                                    # 只留最大连通块：去掉名字条/挂灯等碎片
        import cv2
        n, lab, st, _ = cv2.connectedComponentsWithStats(m.astype(np.uint8), 8)
        if n > 1:
            j = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
            m = lab == j
    except Exception:
        pass
    return m


def _queries(im: Image.Image) -> list:
    """枚举 镜像 × 高度假设，把人物归一到标准 140×140 画布。"""
    m = _fg_mask(im)
    ys, xs = np.where(m)
    if len(xs) < 24:
        return []
    x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
    crop = im.crop((x0, y0, x1 + 1, y1 + 1))
    cw, chh = crop.size
    out = []
    for flip in (0, 1):
        c = crop.transpose(Image.FLIP_LEFT_RIGHT) if flip else crop
        for hgt in (H_STD, int(H_STD * .88), int(H_STD * 1.12)):
            w = max(8, int(round(cw * hgt / max(1, chh))))
            r = c.resize((w, hgt), Image.LANCZOS)
            canvas = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
            canvas.alpha_composite(r, (CX - w // 2, CY - hgt))
            base = Image.new("RGBA", (CW, CH), BG_T)
            base.alpha_composite(canvas)
            out.append(np.asarray(base.convert("RGB"), dtype=np.float32))
    return out


# ------------------------------------------------------------------ 正向渲染 / 打分
def _render(spec: dict, W) -> np.ndarray:
    res = W.c_char_render({**spec, "actions": ["stand1"]})
    f = next(f for f in res["frames"] if f["action"] == "stand1")
    src = Image.open(Path(res["dir"]) / ("f_stand1_%s.png" % f["frame"])).convert("RGBA")
    c = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
    c.alpha_composite(src, (CX - int(f["ox"]), CY - int(f["oy"])))
    base = Image.new("RGBA", (CW, CH), BG_T)
    base.alpha_composite(c)
    return np.asarray(base.convert("RGB"), dtype=np.float32)


def _score(Q: np.ndarray, spec: dict, W) -> float:
    try:
        R = _render(spec, W)
    except Exception:
        return 1e9
    return float(np.abs(Q[ROI] - R[ROI]).mean())


def _pick_query(Qs: list, W) -> np.ndarray:
    """用一套裸装作参照，挑对齐最合理的归一化假设。"""
    if len(Qs) == 1:
        return Qs[0]
    base = {"skin": 0, **{k: "" for k in W.CHAR_SLOTS}}
    base.update(hair="00030000", face="00020000", coat="01040000",
                pants="01060000", shoes="01070000")
    try:
        R = _render(base, W)
        return min(Qs, key=lambda q: float(np.abs(q[ROI] - R[ROI]).mean()))
    except Exception:
        return Qs[0]


# ------------------------------------------------------------------ 候选基因库
_POOL: dict = {}
_POOL_LOCK = threading.Lock()
GENE_CAP = 130                       # 每个 slot 的候选上限


def gene_pool(W) -> dict:
    with _POOL_LOCK:
        if _POOL:
            return _POOL
    sets = {s: set() for s in W.CHAR_SLOTS}
    rng = random.Random(20261118)     # 与 _player_pool_build 同 seed，spec 可复现
    for _ in range(500):
        sp = W._rand_player_look(rng)["spec"]
        for s in W.CHAR_SLOTS:
            v = sp.get(s, "")
            if v:
                sets[s].add(v)
    for s in W.CHAR_SLOTS:
        try:
            ids = [it["id"] for it in W.c_char_parts(s)["items"]]
        except Exception:
            ids = []
        if ids and len(sets[s]) < GENE_CAP:
            need = GENE_CAP - len(sets[s])
            step = max(1, len(ids) // max(1, need))
            for v in ids[::step]:
                sets[s].add(v)
                if len(sets[s]) >= GENE_CAP:
                    break
    with _POOL_LOCK:
        _POOL.update({s: sorted(v) for s, v in sets.items()})
        return _POOL


# ------------------------------------------------------------------ 粗筛（仅缩小候选）
def _hist(rgb: np.ndarray) -> np.ndarray:
    q = np.clip((rgb.reshape(-1, 3) / 85.).astype(np.int32), 0, 2)
    h = np.bincount(q[:, 0] * 9 + q[:, 1] * 3 + q[:, 2], minlength=27).astype(np.float32)
    bq = np.clip((BG / 85.).astype(np.int32), 0, 2)
    h[bq[0] * 9 + bq[1] * 3 + bq[2]] = 0      # 去掉背景色 bin
    s = h.sum()
    return h / s if s > 0 else h


def _coarse(Q: np.ndarray, slot: str, ids: list, W, K: int = 20) -> list:
    y0, y1, x0, x1 = SLOT_ROI.get(slot, (CY - 80, CY + 10, CX - 40, CX + 40))
    qh = _hist(Q[y0:y1, x0:x1])
    scored = []
    for iid in ids:
        try:
            p = W.c_char_icon(slot, iid)
            with Image.open(p) as ic:
                a = np.asarray(ic.convert("RGBA"))
        except Exception:
            continue
        m = a[..., 3] > 16
        if not m.any():
            continue
        ih = _hist(a[..., :3][m])
        scored.append((float(np.abs(qh - ih).sum()), iid))
    scored.sort()
    return [iid for _, iid in scored[:K]]


# ------------------------------------------------------------------ 精排 / 主入口
def recognize(data_url: str, progress=None) -> dict:
    """返回 {spec, conf, score, elapsed, note}；spec 可直接回填 CH.spec。"""
    t0 = time.time()
    W = _wz()
    im = decode_image(data_url)
    Qs = _queries(im)
    if not Qs:
        return {"error": "没找到人物前景（图里人物太小或背景与人物同色）"}
    Q = _pick_query(Qs, W)
    pool = gene_pool(W)

    def say(i, n, stage):
        if progress:
            progress(i, n, stage)

    say(0, 100, "生成候选…")
    cands = {}
    for s in W.CHAR_SLOTS:
        cands[s] = [""] + _coarse(Q, s, pool[s], W, K=20)

    cur = {"skin": 0, **{s: "" for s in W.CHAR_SLOTS}}
    conf = {}
    total = 2 * len(ORDER) * max(1, max(len(v) for v in cands.values()))
    done = [0]
    for rnd in range(2):
        seq = ORDER if rnd == 0 else list(reversed(ORDER))
        for s in seq:
            best, bs, second = "", 1e18, 1e18
            for v in cands[s]:
                t = dict(cur)
                t[s] = v
                # longcoat 与 coat/pants 互斥（_char_spec 同款规则）
                if s == "longcoat" and v:
                    t["coat"] = t["pants"] = ""
                elif s in ("coat", "pants") and v and cur.get("longcoat"):
                    t["longcoat"] = ""
                sc = _score(Q, t, W)
                if sc < bs:
                    second, bs, best = bs, sc, v
                elif sc < second:
                    second = sc
                done[0] += 1
                say(done[0], total, "匹配 %s（第 %d 轮）" % (s, rnd + 1))
            cur[s] = best
            margin = second - bs
            conf[s] = round(min(1., max(0., margin / 8.)), 3)

    return {"spec": cur, "conf": conf, "score": round(_score(Q, cur, W), 3),
            "elapsed": round(time.time() - t0, 1),
            "note": "置信度低的部位可在左侧素材列表里点一下替换"}


if __name__ == "__main__":
    # 自测：固定 seed 重放一套外观，渲染成带背景的 2x 缩放图，再反解
    W = _wz()
    rng = random.Random(20261118)
    true = W._rand_player_look(rng)["spec"]
    R = _render(true, W)
    q = Image.fromarray(R.astype("uint8")).resize((CW * 2, CH * 2), Image.NEAREST)
    buf = io.BytesIO()
    q.save(buf, format="PNG")
    du = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    res = recognize(du)
    if "error" in res:
        print("ERROR", res["error"])
    else:
        hit = sum(1 for s in W.CHAR_SLOTS
                  if res["spec"].get(s, "") == true.get(s, ""))
        print("self-test hit %d/%d  score=%s  elapsed=%ss"
              % (hit, len(W.CHAR_SLOTS), res["score"], res["elapsed"]))
        for s in W.CHAR_SLOTS:
            print("  %-9s true=%-9s got=%-9s %s conf=%s"
                  % (s, true.get(s) or "-", res["spec"].get(s) or "-",
                     "OK" if res["spec"].get(s) == true.get(s) else "XX",
                     res["conf"].get(s)))
