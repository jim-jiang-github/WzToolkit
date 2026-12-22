"""怀旧服 spritesheet 描述符解析与「WZ 路径 → 贴图」注册表。

数据源：12 个 spritesheet_*.bundle 里的 MonoBehaviour 描述符（IL2CPP 客户端，
无类型树）。描述符与它引用的贴图 **同 bundle**：贴图对象名 = `<m_Name>_<atlas_idx>`，
帧是贴图上的一个矩形区域。

描述符 raw 布局（2026-11-15 逆向，2026-11-16 修订两处关键语义，经 12 包验证）::

    0x10-0x1B  m_Script PPtr（该类在所有包里都是 01 00 00 00 0f 10 bb fe …）
    0x1C       u32 名称长度
    0x20..     m_Name（贴图条目名，如 211040102 / EmotionEffect）
    (对齐)
    u32 WZ 路径长度；WZ 路径（如 Map/Map/Map2/211040102）
    u32 atlas 数 n；每项: [u32 哈希长度=32][32 字节哈希][8 字节保留(恒 0)]
    u32 帧数
    每帧: [u32 子路径长度][子路径][对齐]
          u32 atlas_idx —— **裸 int，不是 float**！多 atlas 描述符（如
          Map/Obj/acc1 有 11 页）按 f32 读会得到反常规小数（1~10 → ~1e-44），
          int() 后全是 0，所有帧都被错配到第 0 页。
          6 个 float: x, y, W, H, pivX, pivY
          （x 为区域左边界；**y 是 Unity 底部原点**，自上而下裁时要换成
          H - y - h；piv 为归一化轴心，0.5=中心，可越界）
    u32 inlink 数 n1；每项: [u32 子路径长度][子路径][对齐][u32 目标帧号 v]
    u32 inlink(带 pivot 覆盖) 数 n2；每项: [u32 子路径长度][子路径][对齐]
          [u32 v][f32 pivX][f32 pivY]
    u32 保留（恒 0；空表时三段共 12 字节，即旧版记录的「尾部 12 字节保留」）

inlink = WZ 同图内引用（客户端类 WzSpriteSheetInLink）：子路径不在主帧
表里，其图像 = 主帧表第 v 帧的矩形；n2 列表额外覆盖 pivot。缺失素材统一
指向一张 1x1 占位帧（如 acc1 有 32 个子路径都指帧 711）。

注册表键 = WZ 路径 + "/" + 帧子路径（与 WZJS type18 节点 full path 一致，
去掉 ``/$spritesheetitem`` 后缀即可查表）。
"""
from __future__ import annotations

from pathlib import Path

from vendor.cls_adapter import parse_sprite_descriptor

SCRIPT_SIG = bytes.fromhex("010000000f10bbfe")


def parse_desc(raw: bytes) -> dict:
    return parse_sprite_descriptor(raw)


def build_registry(w_dir: Path, progress=None,
                   inlink_prefixes: tuple = (), main_sink: dict | None = None,
                   inlink_sink: dict | None = None,
                   inlink_filter=None) -> dict:
    """扫描全部 spritesheet_*.bundle，建立注册表。

    贴图解析要点：bundle 里贴图对象名是 ``<m_Name>_<atlas_idx>``，但**会重名**
    （Map/Back/dryRock 与 Map/Tile/dryRock 各有一张 dryRock_0，内容完全不同，
    全库共 62 组）。所以注册表给每个条目记下贴图的 pathID（``p``）：重名时按
    「帧区域全部落在贴图内 + 区域实际有像素」逐个候选解码打分，选出正确的那张。

    inlink_prefixes：只注册 wzpath 以任一前缀开头的描述符的 inlink 条目
    （全库 inlink 有 393 万条，其中发型占 350 万——不过滤会把注册表撑爆；
    地图渲染只需要 ("Map/",)，约 3800 条）。空 = 不过滤全部注册。
    main_sink / inlink_sink：分开收集主帧与 inlink。做人物合成时只要
    Character/ 的 inlink，可以在 main_sink=None 时跳过主帧写入，避免把
    几百万条发型引用塞进普通帧注册表。

    progress: 可选回调 (stage_str, done, total)。
    返回 {"<wzpath/framesub>": {b, t, p, x, y, w, h, px, py}}
    """
    from vendor.cls_adapter import load_bundle  # 延迟导入：只有建库时才需要

    bundles = sorted(w_dir.glob("spritesheet_*.bundle"),
                    key=lambda p: p.stat().st_size, reverse=True)
    reg: dict[str, dict] = main_sink if main_sink is not None else {}
    dup = 0
    for bi, bpath in enumerate(bundles):
        if progress:
            progress(f"spritesheet {bi + 1}/{len(bundles)}：{bpath.name[12:22]}…", bi, len(bundles))
        env = load_bundle(bpath, source_dir=w_dir)
        # 贴图名 → [(pathID, w, h, obj)]
        texs: dict[str, list] = {}
        for o in env.objects:
            if o.type.name != "Texture2D":
                continue
            d = o.read()
            texs.setdefault(d.m_Name, []).append((o.path_id, d.m_Width, d.m_Height, o))
        chosen: dict[tuple, int] = {}           # (name, atlas_idx, 帧签名) → pathID 缓存
        img_cache: dict[int, object] = {}

        def pick(tex_name: str, frames: list):
            """在同名候选里选正确贴图：先按区域越界筛，再按内容覆盖率。"""
            cands = texs.get(tex_name) or []
            if not cands:
                return None
            if len(cands) == 1:
                return cands[0]
            fit = [c for c in cands
                   if all(c[1] >= x + w and c[2] >= y + h
                          for _, _, x, y, w, h, _, _ in frames)]
            pool = fit or cands
            if len(pool) == 1:
                return pool[0]

            def score(c):
                pid, tw, th, obj = c
                try:
                    if pid not in img_cache:
                        img_cache[pid] = obj.read().image.convert("RGBA")
                    im = img_cache[pid]
                except Exception:               # noqa: BLE001
                    return -1
                good = 0
                for _, _, x, y, w, h, _, _ in frames:
                    if x + w > tw or y + h > th:
                        continue
                    # 帧 y 是 Unity 底部原点（见 clsmap.BundleTex.frame）
                    yy = th - y - h
                    if yy < 0:
                        continue
                    box = im.crop((x, yy, x + w, yy + h))
                    if box.getchannel("A").getextrema()[1] > 8:
                        good += 1
                return good

            return max(pool, key=score)

        for o in env.objects:
            if o.type.name != "MonoBehaviour":
                continue
            raw = o.get_raw_data()
            if len(raw) < 0x20:
                continue
            try:
                d = parse_desc(raw)
            except ValueError:
                continue
            by_atlas: dict[int, list] = {}
            for fr in d["frames"]:
                by_atlas.setdefault(fr[0], []).append(fr)
            resolved: dict[int, tuple] = {}
            for idx, frames in by_atlas.items():
                tex_name = f"{d['name']}_{idx}"
                c = pick(tex_name, frames)
                if c is not None:
                    resolved[idx] = c
            frs = d["frames"]
            if main_sink is not None:
                for atlas_idx, sub, x, y, w, h, px, py in frs:
                    c = resolved.get(atlas_idx)
                    if c is None:
                        continue                        # 贴图不存在：跳过该帧
                    key = f"{d['wzpath']}/{sub}" if sub else d["wzpath"]
                    entry = {"b": bpath.name, "t": f"{d['name']}_{atlas_idx}",
                             "p": c[0], "x": x, "y": y, "w": w, "h": h,
                             "px": round(px, 4), "py": round(py, 4)}
                    if key in reg and reg[key] != entry:
                        dup += 1
                    reg[key] = entry
            # inlink 用目标帧的矩形，像素图直接复用目标帧的缓存 PNG。
            # alias 保存目标帧键，避免为几百万条引用重复裁图落盘。
            sink = inlink_sink if inlink_sink is not None else reg
            for sub, v, px, py in d.get("inlinks", ()):
                if not sub or not (0 <= v < len(frs)):
                    continue
                if inlink_filter is not None \
                        and not inlink_filter(d["wzpath"], sub, v, px, py):
                    continue
                if inlink_prefixes and not d["wzpath"].startswith(inlink_prefixes):
                    continue
                key = f"{d['wzpath']}/{sub}"
                if key in sink:
                    continue
                _, tsub, x, y, w, h, tpx, tpy = frs[v]
                c = resolved.get(frs[v][0])
                if c is None:
                    continue
                base = f"{d['wzpath']}/{tsub}" if tsub else d["wzpath"]
                sink[key] = {"b": bpath.name,
                             "t": f"{d['name']}_{frs[v][0]}",
                             "p": c[0], "x": x, "y": y, "w": w, "h": h,
                             "px": round(px if px is not None else tpx, 4),
                             "py": round(py if py is not None else tpy, 4),
                             "alias": base}
    if dup and progress:
        progress(f"警告：{dup} 个键跨包重复", len(bundles), len(bundles))
    return reg
