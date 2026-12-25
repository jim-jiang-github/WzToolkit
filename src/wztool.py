# -*- coding: utf-8 -*-
"""wztool —— WzToolkit 命令行工具（CLI-first，供人类与其他程序/AI 直接调用）。

功能：导入 .wz → 转成 .nx → 浏览导出怪物素材（逐帧动画 PNG + 锚点 manifest）与地图
（map.json / 贴图 / 渲染预览 / 客户端画面窗口 / 小地图 / 截图找图）；
另有 YOLO 训练集合成（游戏画面帧 + 精确标注，相机按客户端模型采样）。
所有子命令都支持 --json 机器可读输出；退出码：0 成功，1 业务错误，2 参数错误。

常用示例::

    wztool workspace "D:/MapleStory/nxrun"        # 1. 设置工作区（放 .wz/.nx 的目录；
                                                  #    也可以直接选国服客户端目录
                                                  #    如 ...\\冒险岛online\\mxdclassic，
                                                  #    会自动定位旁边 mxd\\Data）
    wztool convert Map.wz Mob.wz String.wz        # 2. wz → nx（耗时任务，同步执行；
                                                  #    国服模式自动做全量转换到 .cache\\cn）
    wztool mobs --json                            # 3. 列出全部怪物（JSON）
    wztool mob-export 0100100                     # 4. 导出一只怪的全部动画帧
    wztool maps --json                            # 5. 列出全部地图（JSON）
    wztool map-export 000050000 --mobs            # 6. 导出地图（预览图带怪物）
    wztool map-minimap 000050000                  # 7. 渲染游戏内小地图
    wztool map-pathdata 102000000 --cls          # 8. 导出寻路数据包（小地图+全图+标注）
    wztool web                                    # 9. 启动 Web 页面（人看，可选；
                                                  #    双击 wztool.exe 不带参数 = 这条）

坐标与文件格式与客户端一致：怪物帧 PNG 带锚点(ox,oy=脚底中心)，
地图 map.json 含刷怪表(life)/地面(foothold)/绳梯(ladderRope)。
"""
from __future__ import annotations

import argparse
import base64
import csv
import gc
import gzip
import hashlib
import importlib.util
import io
import json
import math
import multiprocessing
import os
import random
import re
import subprocess
import struct
import sys
import threading
import time
import zipfile
from collections import Counter, OrderedDict
from concurrent.futures import (FIRST_COMPLETED, ProcessPoolExecutor,
                                ThreadPoolExecutor, as_completed, wait)
from pathlib import Path

# 图片找图只用到 cv2 + numpy；缺了别拦着其它功能，调用时再报错
try:
    import cv2
    import numpy as np
except ImportError:                            # pragma: no cover
    cv2 = None
    np = None

# ---------------------------------------------------------------- 路径与常量

if getattr(sys, "frozen", False):
    # 打包后的 .cache / .exports / workspace.json 始终按 exe 所在目录计算。
    # vendor / webui 这类只读资源来自 PyInstaller 的临时解压目录。
    _exe_dir = Path(sys.executable).resolve().parent
    _ME = getattr(sys, "_MEIPASS", None)
    ROOT = _exe_dir
    VENDOR = Path(_ME) / "vendor" if _ME and (Path(_ME) / "vendor").exists() else ROOT / "vendor"
else:
    # 源码模式：本文件在 src\ 里，往上找带 vendor\ / webui\ 的那层当项目根
    ROOT = Path(__file__).resolve().parent
    for _cand in (ROOT, *ROOT.parents):
        if (_cand / "vendor").exists() or (_cand / "webui").exists():
            ROOT = _cand
            break
    VENDOR = ROOT / "vendor"

# vendor\ 是隐式命名空间包：脚本直跑（python src\wztool.py）时 sys.path[0]=src\，
# 仓库根不在路径里，`from vendor.clssprite import ...` 会炸（exe 里 PyInstaller
# 已打包 vendor 没这问题）。把根塞进 sys.path，两种跑法通吃。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BIN = ROOT / "bin"
# 打包后的 exe 常被单独放到一个目录（例如 D:\bin），原生工具就和 exe 同层。
# 标准项目布局仍用 ROOT\bin；只有找不到时才回退到 exe 同目录。
if getattr(sys, "frozen", False) and not (BIN / "NoLifeWzToNx.exe").exists():
    _exe_dir = Path(sys.executable).resolve().parent
    if (_exe_dir / "NoLifeWzToNx.exe").exists():
        BIN = _exe_dir
CACHE = ROOT / ".cache"
EXPORTS = ROOT / ".exports"
RUNTIME_TMP = ROOT / ".runtime"                  # PyInstaller 解包与临时文件，同样留在程序目录
WEBUI = ROOT / "webui"                          # Web UI 页面目录（cli.html）
if not WEBUI.exists() and getattr(sys, "frozen", False):   # 举例：exe 单独丢在别处
    WEBUI = Path(getattr(sys, "_MEIPASS", ROOT)) / "webui"
STATE = ROOT / "workspace.json"                # 记住上次选的工作区
CN_NX = CACHE / "cn"                           # 国服官方数据转换出的 .nx（写安装目录没权限）

if getattr(sys, "frozen", False):
    # --runtime-tmpdir 只控制 bootloader 最早的一次解包；这里继续把 Python 与
    # 第三方库创建的临时文件也限制在程序目录，避免再写系统 %TEMP%。
    RUNTIME_TMP.mkdir(parents=True, exist_ok=True)
    for _tmp_env in ("TEMP", "TMP", "TMPDIR"):
        os.environ[_tmp_env] = str(RUNTIME_TMP)
    import tempfile as _tempfile
    _tempfile.tempdir = str(RUNTIME_TMP)

TOOLS = ("NoLifeWzToNx", "nxmap", "nxmob", "nxnpc", "nxscan", "nxchar", "nxpet")


class CliError(Exception):
    """业务错误：message 给人/AI 看，code 是建议的退出码。"""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 公共状态

_lock = threading.Lock()
_ws: Path | None = None                        # 工作区（放 .wz / .nx 的目录，或国服客户端目录）
_job: dict = {"id": 0, "running": False, "log": [], "done": 0, "total": 0,
             "error": "", "stage": ""}
_lists: dict = {}                              # mobs / maps / life 缓存（键: 文件 mtime）
_BOSS_REF: dict | None = None                  # boss 参照表懒加载
_MOB_STATS: dict | None = None                 # 服务端怪物数值表懒加载
_UNSET = object()                              # 国服探测哨兵：None=确认不是，对象=还没探测
_cn_data: Path | None | object = _UNSET


def _save_ws() -> None:
    STATE.write_text(json.dumps({"workspace": str(_ws) if _ws else ""}),
                     encoding="utf-8")


def _load_ws() -> None:
    global _ws
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        raw = (d.get("workspace") or "").strip()
        # 注意：Path("") 会变成 Path(".")（当前目录）——空值必须在这里挡掉
        p = Path(raw) if raw and raw != "." else None
        _ws = p if (p and p.is_dir()) else None
    except (OSError, ValueError):
        _ws = None


_load_ws()


def tools_ok() -> bool:
    return all((BIN / f"{n}.exe").exists() for n in TOOLS)


def _need_tools() -> None:
    if not tools_ok():
        raise CliError("bin\\ 里缺原生工具（NoLifeWzToNx/nxmap/nxmob/nxnpc/nxscan/nxchar/nxpet）—— "
                       "在项目目录跑一次 scripts\\build.bat，它会把缺的编出来", 1)


# ---------------------------------------------------------------- 国服官方数据源

def _cn_detect(p: Path | None) -> Path | None:
    """给定用户选的目录，找出国服官方客户端的 Data 目录（没有则 None）。

    认这几种选法：mxd\\Data 本身、mxd 根、mxdclassic（位图在旁边 mxd\\Data）、
    冒险岛online 根。判定标志：Map/Map/Map0/Map0_000.wz 存在。
    """
    if p is None:
        return None

    def ok(d: Path) -> bool:
        return (d / "Map" / "Map" / "Map0" / "Map0_000.wz").is_file()

    cands = [p / "Data", p]
    up = p
    for _ in range(3):                          # 向上找几层（覆盖 mxdclassic / 安装根）
        up = up.parent
        if up == up.parent:
            break
        cands += [up / "mxd" / "Data", up / "Data"]
    for c in cands:
        if ok(c):
            return c
    return None


def _cn_mode() -> Path | None:
    """当前工作区是不是国服官方数据源；是则返回 Data 目录（带缓存）。"""
    global _cn_data
    if _cn_data is _UNSET:
        _cn_data = _cn_detect(_ws)
    return _cn_data if isinstance(_cn_data, Path) else None


def _nx_dir() -> Path:
    """原生工具的运行目录（.nx 所在处）。

    classic 模式 = 工作区（用户自己放 .wz 转出来的 .nx）；
    国服模式 = .cache\\cn（从安装目录转换出来的成品，安装目录只读）。
    """
    cn = _cn_mode()
    if cn is not None:
        return CN_NX
    return _need_ws()


def _need_ws() -> Path:
    if _ws is None:
        raise CliError("还没有设置工作区：先运行 wztool workspace <放 .wz 的目录>", 1)
    return _ws


def _run(args: list[str], cwd: Path, timeout: int = 1200) -> str:
    """跑一个原生工具（以工作区为 cwd，工具按 cwd 定位 .nx），返回 stdout。
    非零退出码 = 失败，把 stderr 尾巴带进异常（否则上层只会报含糊的"没有数据"）。"""
    exe = BIN / (args[0] + ".exe")
    if not exe.exists():
        raise CliError(f"缺原生工具 {exe.name}（跑一次 scripts\\build.bat 会自动编译）", 1)
    r = subprocess.run([str(exe)] + args[1:], cwd=str(cwd), capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if r.returncode != 0:
        tail = "\n".join((r.stderr or r.stdout or "").strip().splitlines()[-5:])
        raise CliError(f"{exe.name} {' '.join(args[1:3])} 失败（exit {r.returncode}）\n{tail}", 1)
    return r.stdout or ""


# ---------------------------------------------------------------- 渲染器

_R = None


def _render_mod():
    """导入 vendor/render_map.py（dataclass 模块要先进 sys.modules）。"""
    global _R
    if _R is not None:
        return _R
    p = VENDOR / "render_map.py"
    if not p.exists():
        raise CliError(f"缺渲染器 {p}", 1)
    spec = importlib.util.spec_from_file_location("_wztk_render_map", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    _R = mod
    return mod


def _render_preview(map_dir: Path, out_png: Path, no_bg: bool = False,
                    modern_bg: bool = False) -> dict:
    """按 **真实尺寸（1:1）** 渲染地图 PNG（客户端渲染就是 1:1，缩放由 UI 负责）。

    缓存：PNG 旁边写一个同名的 `.meta` 记录渲染参数。早期版本渲染的是缩到 1600 宽的
    小图，没有 meta 就当作过期重渲（否则会一直命中旧的小图）。
    """
    from PIL import Image
    # v2 = 渲染器改成客户端顺序（同层 obj 先画、tile 后画）；
    # v3 = 背景平铺去掉「拉伸补缝」，对齐客户端 MapBackgrounds 的原始尺寸平铺；
    # v4 = 同层 tile/obj 按 z 归并（tile 的 z 改从瓦片图节点取）
    # v5 = 撤销 v4 的归并：照客户端 TilesObjs::draw 同层 obj 全画完再画 tile
    #      （z 归并会让 L3/L5 的物件盖住地面瓦片，岩路III/军营实测）
    meta = out_png.with_suffix(".meta")
    if modern_bg:
        import hashlib
        src = map_dir / "map.json"
        stamp_data = src.read_bytes() if src.exists() else b""
        stamp = ("native-1x-v24 "
                 f"no_bg={int(bool(no_bg))} modern_bg=1 "
                 f"map={hashlib.sha256(stamp_data).hexdigest()}\n")
    else:
        stamp = (f"native-1x-v21 no_bg={int(bool(no_bg))} "
                 f"modern_bg=0\n")
    fresh = out_png.exists() and meta.exists() and meta.read_text() == stamp
    if not fresh:
        import tempfile
        R = _render_mod()
        out_png.parent.mkdir(parents=True, exist_ok=True)
        # 多进程并发导同一张图时都会来渲染：先写临时文件，再原子替换，
        # 避免互相把对方的半成品 PNG 读进来/覆盖掉
        fd, tmp = tempfile.mkstemp(suffix=".png", dir=out_png.parent)
        os.close(fd)
        try:
            os.unlink(tmp)
            R.render_file(str(map_dir), str(tmp), max_width=None, no_bg=no_bg,
                          modern_bg=modern_bg)
            os.replace(tmp, out_png)
            meta.write_text(stamp)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    import time as _t
    for _ in range(50):           # 对方刚 replace 完的一瞬可能撞上 FileNotFoundError
        try:
            with Image.open(out_png) as im:
                return {"w": im.width, "h": im.height}
        except FileNotFoundError:
            _t.sleep(0.2)
    with Image.open(out_png) as im:
        return {"w": im.width, "h": im.height}


# ---------------------------------------------------------------- 名字表

_mob_names: dict[str, str] | None = None


def mob_names() -> dict[str, str]:
    """怪物中文名兜底表（vendor/Mob.txt，"id - 名字" 每行一条）。"""
    global _mob_names
    if _mob_names is not None:
        return _mob_names
    out: dict[str, str] = {}
    p = VENDOR / "Mob.txt"
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if " - " in line:
                k, v = line.split(" - ", 1)
                out[k.strip()] = v.strip()
    _mob_names = out
    return out


# ---------------------------------------------------------------- 核心功能
# 每个函数返回 dict（即 --json 的输出 / web API 的响应体），错误抛 CliError。

def c_state() -> dict:
    cn = _cn_mode()
    return {"workspace": str(_ws) if _ws else None,
            "cn": {"data": str(cn), "nx_dir": str(CN_NX)} if cn else None,
            "cls": _cls_state(),
            "wzjs": _wzjs_state(),
            "assets": _cls_assets_state(),
            "icons": _cls_icons_state(),
            "frames": _cls_frame_cache_state(),
            "dmg": _dmg_state(),
            "player_pool": _player_pool_state(),
            "tools_ok": tools_ok(),
            "cache": str(CACHE),
            "exports": str(EXPORTS),
            "runtime": str(RUNTIME_TMP),
            "ui": c_ui()["ui"]}


def c_ui() -> dict:
    """前端版本戳 = cli.html 的 mtime。页面定时比对，发现新版自动刷新
    （否则重新打包后，开着的旧标签页会一直停在老界面上）。"""
    try:
        return {"ui": int((WEBUI / "cli.html").stat().st_mtime)}
    except OSError:
        return {"ui": 0}


def c_browse(path: str = "") -> dict:
    """列目录（选工作区用）。path 为空 = 磁盘根。"""
    p = Path(path or "")
    if path and not p.is_dir():
        raise CliError(f"不是目录：{p}", 2)
    if not path:
        import string as _s
        from ctypes import windll
        drives = []
        bitmask = windll.kernel32.GetLogicalDrives()
        for i, letter in enumerate(_s.ascii_uppercase):
            if bitmask & (1 << i):
                drives.append(f"{letter}:\\")
        return {"path": "", "dirs": drives}
    dirs = []
    try:
        for c in sorted(p.iterdir()):
            if c.is_dir() and not c.name.startswith("$"):
                dirs.append(c.name)
    except PermissionError:
        pass
    return {"path": str(p), "dirs": dirs[:500]}


def c_pickdir(initial: str = "") -> dict:
    """弹 Windows **现代**「选择文件夹」对话框（IFileOpenDialog + FOS_PICKFOLDERS，
    跟资源管理器/「另存为」同款：左侧导航栏、地址栏、搜索框、可新建文件夹）。
    initial 为初始定位目录；取消返回 {"path": ""}。

    全用 ctypes 直调 COM，零第三方依赖（PyInstaller 不用带 tkinter）。
    两个 64 位坑必须显式声明类型，否则指针被截成 32 位：
      - GetForegroundWindow 的返回值（HWND）
      - COM 接口方法（一律按 c_void_p 传 this + 手工走虚表）
    """
    import ctypes
    from ctypes import wintypes

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32
    HR = ctypes.c_long                     # HRESULT（32 位有符号）

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

    ole32.CLSIDFromString.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(GUID)]
    ole32.CLSIDFromString.restype = HR
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    user32.GetForegroundWindow.restype = wintypes.HWND

    def _guid(lit: str) -> GUID:
        g = GUID()
        ole32.CLSIDFromString(lit, ctypes.byref(g))
        return g

    def _vt(obj, idx: int, restype, *argtypes):
        """取 COM 对象虚表第 idx 项，包成可调用函数（第一个参数固定为 this）。"""
        vt = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vt[idx])

    clsid = _guid("{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}")     # CLSID_FileOpenDialog
    iid = _guid("{D57C7288-D4AD-4768-BE02-9D969532D960}")       # IID_IFileOpenDialog
    iid_item = _guid("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")  # IID_IShellItem

    hr_init = ole32.CoInitializeEx(None, 0x2)                   # COINIT_APARTMENTTHREADED
    try:
        dlg = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, 1,
                                    ctypes.byref(iid), ctypes.byref(dlg))
        if hr < 0 or not dlg:
            return _pickdir_legacy()                            # 极老系统才走这里
        release = _vt(dlg, 2, ctypes.c_ulong)                   # IUnknown::Release
        try:
            get_opt = _vt(dlg, 10, HR, ctypes.POINTER(ctypes.c_uint))   # GetOptions
            set_opt = _vt(dlg, 9, HR, ctypes.c_uint)                    # SetOptions
            set_title = _vt(dlg, 17, HR, ctypes.c_wchar_p)              # SetTitle
            set_folder = _vt(dlg, 12, HR, ctypes.c_void_p)              # SetFolder
            show = _vt(dlg, 3, HR, wintypes.HWND)                       # IModalWindow::Show
            get_result = _vt(dlg, 20, HR, ctypes.POINTER(ctypes.c_void_p))

            opt = ctypes.c_uint(0)
            if get_opt(dlg, ctypes.byref(opt)) >= 0:
                # NOCHANGEDIR(0x8)|PICKFOLDERS(0x20)|FORCEFILESYSTEM(0x40)|PATHMUSTEXIST(0x800)
                set_opt(dlg, opt.value | 0x8 | 0x20 | 0x40 | 0x800)
            set_title(dlg, "选择工作区 —— 游戏客户端目录（mxdclassic / 冒险岛online）")

            if initial:                                          # 打开时定位到上次的目录
                psi = ctypes.c_void_p()
                shell32.SHCreateItemFromParsingName.restype = HR
                shell32.SHCreateItemFromParsingName.argtypes = [
                    ctypes.c_wchar_p, ctypes.c_void_p,
                    ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
                if shell32.SHCreateItemFromParsingName(
                        initial, None, ctypes.byref(iid_item), ctypes.byref(psi)) >= 0 and psi:
                    set_folder(dlg, psi)
                    _vt(psi, 2, ctypes.c_ulong)(psi)             # Release

            if show(dlg, user32.GetForegroundWindow()) < 0:       # 用户点了取消
                return {"path": ""}
            item = ctypes.c_void_p()
            if get_result(dlg, ctypes.byref(item)) < 0 or not item:
                return {"path": ""}
            try:
                get_name = _vt(item, 5, HR, ctypes.c_uint,
                               ctypes.POINTER(ctypes.c_wchar_p))  # IShellItem
                buf = ctypes.c_wchar_p()
                if get_name(item, 0x80058000, ctypes.byref(buf)) < 0:   # SIGDN_FILESYSPATH
                    return {"path": ""}
                out = buf.value or ""
                ole32.CoTaskMemFree(ctypes.cast(buf, ctypes.c_void_p))
            finally:
                _vt(item, 2, ctypes.c_ulong)(item)               # Release
            p = Path(out)
            return {"path": str(p)} if p.is_absolute() and p.is_dir() else {"path": ""}
        finally:
            release(dlg)
    finally:
        if hr_init >= 0:
            ole32.CoUninitialize()


def _pickdir_legacy() -> dict:
    """兜底：老式 SHBrowseForFolder（仅在 IFileOpenDialog 创建失败时使用）。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    ole32.CoInitializeEx(None, 0x2)
    try:
        class BROWSEINFO(ctypes.Structure):
            _fields_ = [("hwndOwner", wintypes.HWND),
                        ("pidlRoot", ctypes.c_void_p),
                        ("pszDisplayName", ctypes.c_wchar_p),
                        ("lpszTitle", ctypes.c_wchar_p),
                        ("ulFlags", ctypes.c_uint),
                        ("lpfn", ctypes.c_void_p),
                        ("lParam", ctypes.c_void_p),
                        ("iImage", ctypes.c_int)]
        shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFO)]
        shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        user32.GetForegroundWindow.restype = wintypes.HWND
        bi = BROWSEINFO()
        bi.hwndOwner = user32.GetForegroundWindow()
        bi.lpszTitle = "选择工作区：游戏客户端目录（mxdclassic / 冒险岛online）"
        disp = ctypes.create_unicode_buffer(wintypes.MAX_PATH)  # 必须留引用，否则被 GC
        bi.pszDisplayName = ctypes.cast(disp, ctypes.c_wchar_p)
        bi.ulFlags = 0x1 | 0x40
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
        if not pidl:
            return {"path": ""}
        out = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        ok = shell32.SHGetPathFromIDListW(pidl, ctypes.cast(out, ctypes.c_wchar_p))
        ole32.CoTaskMemFree(pidl)
        p = Path(out.value) if ok else None
        return {"path": str(p)} if (p and p.is_absolute() and p.is_dir()) else {"path": ""}
    finally:
        ole32.CoUninitialize()


def c_workspace(path: str) -> dict:
    """设为工作区。classic 模式列里面的 .wz（含是否已转 .nx）；
    选的是国服官方客户端目录时自动切国服模式（数据源 = 自动定位的 Data 目录）。"""
    global _ws, _cn_data
    p = Path(path or "")
    if not p.is_dir():
        raise CliError(f"不是目录：{p}", 2)
    _ws = p
    _cn_data = _UNSET
    _lists.clear()
    try:
        _save_ws()
    except OSError as e:
        raise CliError(f"工作区已设置但没能写入 {STATE.name}: {e}", 1)
    cn = _cn_mode()
    if cn is not None:
        map_nx = CN_NX / "Map.nx"
        mob_nx = CN_NX / "Mob.nx"
        npc_nx = CN_NX / "Npc.nx"
        char_nx = CN_NX / "Character.nx"
        skill_nx = CN_NX / "Skill.nx"
        pet_nx = CN_NX / "Pet.nx"

        def gb(f: Path) -> float:
            return round(f.stat().st_size / 1073741824, 1) if f.exists() else 0
        return {"workspace": str(p),
                "cn": {"data": str(cn),
                       "nx_dir": str(CN_NX),
                       "map_nx": map_nx.exists(),
                       "map_nx_mb": round(map_nx.stat().st_size / 1048576) if map_nx.exists() else 0,
                       "string_nx": (CN_NX / "String.nx").exists(),
                       "mob_nx": mob_nx.exists(),
                       "mob_nx_gb": gb(mob_nx),
                       "npc_nx": npc_nx.exists(),
                       "npc_nx_gb": gb(npc_nx),
                       "char_nx": char_nx.exists(),
                       "char_nx_gb": gb(char_nx),
                       "skill_nx": skill_nx.exists(),
                       "pet_nx": pet_nx.exists(),
                       "pet_nx_mb": round(pet_nx.stat().st_size / 1048576) if pet_nx.exists() else 0,
                       "skill_nx_gb": gb(skill_nx)},
                # 怀旧服小地图库状态（工作区= mxdclassic / 安装根时能定位 Unity 数据包）
                "cls": _cls_state(),
                # 怀旧服大图库状态（WZJS 1750 张可渲染地图；stale=客户端更新过要重建）
                "wzjs": _wzjs_state(),
                # 怀旧服人物 / 怪物 / 宠物 / 技能 / 特效素材目录
                "assets": _cls_assets_state(),
                # 怀旧服掉落物 / 装备图鉴图标
                "icons": _cls_icons_state(),
                # 怀旧服全素材逐帧图片缓存状态
                "frames": _cls_frame_cache_state(),
                # 伤害数字库状态（Effect/BasicEff.img 的 No* 数字集）
                "dmg": _dmg_state(),
                # 玩家外观池（YOLO 导出每窗口读现成 PNG，避免逐窗口 nxchar）
                "player_pool": _player_pool_state()}
    files = []
    for f in sorted(p.glob("*.wz")):
        if f.name.endswith(".segs"):           # 下载器没下完的标记
            continue
        nx = f.with_suffix(".nx")
        files.append({"name": f.name, "size_mb": round(f.stat().st_size / 1048576, 1),
                      "nx": nx.name if nx.exists() else None,
                      "nx_mb": round(nx.stat().st_size / 1048576, 1) if nx.exists() else 0})
    return {"workspace": str(p), "wz": files}


# 转换（wz→nx）：CLI 同步执行；web 后台线程 + job 轮询。核心都是这个 work()。

def _convert_pick(ws: Path, names: list[str], force: bool) -> list[Path]:
    _need_tools()
    todo = []
    for n in names:
        wz = ws / n
        if not wz.is_file() or wz.suffix != ".wz":
            raise CliError(f"文件不在工作区：{n}", 2)
        if force or not wz.with_suffix(".nx").exists():
            todo.append(wz)
    return todo


def _convert_one(wz: Path, log) -> None:
    log(f"=== {wz.name}（{wz.stat().st_size / 1048576:.0f} MB）转换中 …")
    t0 = time.time()
    exe = BIN / "NoLifeWzToNx.exe"
    r = subprocess.run([str(exe), "-c", wz.name], cwd=str(wz.parent),
                        capture_output=True, text=True, encoding="utf-8", errors="replace")
    for x in (r.stdout or "").strip().splitlines()[-2:]:
        if x.strip():
            log(f"  {x}")
    nx = wz.with_suffix(".nx")
    if r.returncode != 0 or not nx.exists():
        raise RuntimeError(f"{wz.name} 转换失败（exit {r.returncode}）")
    log(f"  OK {nx.name} {nx.stat().st_size / 1048576:.1f} MB，用时 {time.time() - t0:.1f}s")


def c_convert(names: list[str], force: bool, log) -> dict:
    """把 .wz 转成 .nx。CLI 同步跑；web 传一个往 _job 里记日志的 log。

    工作区是国服官方数据源时忽略 names，直接做国服全量转换（Map.nx + String.nx）。
    """
    if _cn_mode() is not None:
        default = ["String.nx", "Map.nx", "Mob.nx", "Npc.nx", "Character.nx", "Skill.nx", "Pet.nx"]
        only = [n for n in names if n] or default
        return c_convert_cn(log, only)
    ws = _need_ws()
    todo = _convert_pick(ws, names, force)
    if not todo:
        return {"started": False, "total": 0,
                "message": "选中的都已是 .nx（要重转加 --force）"}
    for wz in todo:
        _convert_one(wz, log)
    return {"started": True, "total": len(todo), "done": len(todo)}


# 国服官方客户端转换（.cache\cn\）-------------------------------------------

def _cn_wz2nx(work: Path, src: str, out: str, mounts: list[tuple[str, str]],
              prefix: str, only: str | None, log, timeout: int = 14400,
              sub=None) -> None:
    """调 NoLifeWzToNx 转一个国服 WZ 卷（work 是 ASCII 可见的卷根），产物写到 out。

    prefix 为空 = 不加 --prefix（img 直接落在 .nx 根，Mob.nx 用这种经典布局）。
    sub(text, size) 可选：流式刷新点——wz2nx 每进入一个阶段（解析输入/写入位图…）
    报一次，另有线程每 2 秒轮询产物大小报"已写 X MB"，让单项转换几十分钟里
    进度条也能动（wz2nx 本身不打百分比）。"""
    exe = BIN / "NoLifeWzToNx.exe"
    cmd = [str(exe), "-c", src]
    if prefix:
        cmd += ["--prefix", prefix]
    for name, path in mounts:
        cmd += ["--mount", f"{name}={path}"]
    if only:
        cmd += ["--only", only]
    cmd += ["--out", out]
    log(f"  转换 {src}（挂载 {len(mounts)} 个卷）…")
    t0 = time.time()
    outp = Path(out)
    if sub is None:
        sub = lambda text, size: None        # noqa: E731
    stop = threading.Event()
    state = {"stage": ""}

    def poll_size() -> None:
        # 产物 .nx 边写边长（先节点/字符串，位图持续 append）——大小就是最诚实的活动信号
        while not stop.wait(2.0):
            if time.time() - t0 > timeout:       # 原 subprocess.run 的超时语义
                try:
                    p.kill()
                except BaseException:
                    pass
                return
            try:
                sz = outp.stat().st_size if outp.exists() else 0
            except OSError:
                sz = 0
            txt = f"已写 {sz / 1048576:.0f} MB"
            if state["stage"]:
                txt = f"{state['stage']} · {txt}"
            sub(txt, sz)

    threading.Thread(target=poll_size, daemon=True).start()
    p = None
    STAGES = {"Parsing input": "解析输入", "Parsing uol": "解析 UOL",
              "Parsing source": "解析源卷", "Parsing _outlink": "解析 outlink",
              "Parsing _inlink": "解析 inlink", "Opening output": "打开输出",
              "Writing nodes": "写入节点", "Writing strings": "写入字符串",
              "Writing audio": "写入音频", "Writing bitmaps": "写入位图"}
    try:
        p = subprocess.Popen(cmd, cwd=str(work), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, bufsize=0)
        seen: set[str] = set()
        buf = b""
        while True:
            chunk = p.stdout.read(256) if p.stdout else b""
            if not chunk:
                break
            buf += chunk
            for k, cn in STAGES.items():
                if k.encode() in buf and cn not in seen:
                    seen.add(cn)
                    state["stage"] = cn
                    sub(cn, -1)          # 阶段细节走 sub 追加到进度条文案，不再刷日志占屏
            if len(buf) > 8192:
                buf = buf[-4096:]
        rc = p.wait()
    finally:
        stop.set()
    if rc != 0 or not outp.exists():
        tail = "\n".join(buf.decode("utf-8", "replace").strip().splitlines()[-5:])
        raise RuntimeError(f"{src} 转换失败（exit {rc}）\n{tail}")
    log(f"  OK {outp.name} {outp.stat().st_size / 1048576:.0f} MB，"
        f"用时 {time.time() - t0:.0f}s")


def _cn_workdir(data: Path) -> Path:
    """wz2nx 用 ANSI 接口打开文件，中文安装路径打不开——
    非 ASCII 时建一个 ASCII 目录联接（.cache\\cn\\data）指过去再转。"""
    try:
        str(data).encode("ascii")
        return data
    except UnicodeEncodeError:
        link = CN_NX / "data"
        if not link.exists():
            link.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(data)],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            if not link.exists():
                raise CliError(f"建目录联接失败：{r.stderr.strip()}", 1)
        return link


def c_convert_cn(log, only: list[str] | None = None, prog=None) -> dict:
    """国服官方客户端 → .cache\\cn\\：Map.nx（10 个地图分片 + Back/Tile/Obj 全量位图）
    + String.nx（地图名等中文表）+ Mob.nx（全部怪物素材——怪物的 canvas 分片本身
    就带完整帧结构）+ Character.nx（人物光板/头发/脸/装备部位，供 nxchar 用）。
    产物是经典布局，nxmap/nxmob/nxscan/nxchar 直接可用。
    Map.nx 要解压并重压约 9 GB 位图，一次大约 10~40 分钟（做完永久缓存）。

    only 非空 = 只转这几项（按需转换，用户点哪行的「转换」就转哪个）。
    prog(stage, done) 可选：每开始一项回调一次（done = 已完成的项数），
    供 WebUI 进度条实时显示当前在转哪个，不然 Map.nx 一转几十分钟进度条不动。"""
    data = _cn_mode()
    if data is None:
        raise CliError("不是国服官方数据源", 1)
    _need_tools()
    CN_NX.mkdir(parents=True, exist_ok=True)
    work = _cn_workdir(data)
    map_nx = CN_NX / "Map.nx"
    str_nx = CN_NX / "String.nx"
    mob_nx = CN_NX / "Mob.nx"
    npc_nx = CN_NX / "Npc.nx"
    char_nx = CN_NX / "Character.nx"
    skill_nx = CN_NX / "Skill.nx"
    pet_nx = CN_NX / "Pet.nx"
    todo = []
    for name, path in (("String.nx", str_nx), ("Map.nx", map_nx), ("Mob.nx", mob_nx),
                       ("Npc.nx", npc_nx),
                       ("Character.nx", char_nx), ("Skill.nx", skill_nx),
                       ("Pet.nx", pet_nx)):
        if only and name not in only:
            continue
        if not path.exists():
            todo.append(name)
    if not todo:
        return {"started": False, "total": 0,
                "message": "国服数据已转换完成（.cache\\cn）"}

    # 单项内部进度：wz2nx 不打百分比，用"产物已写大小 / 该项预估大小"估一个，
    # 估算不必精确（目的只是让进度条在几十分钟里持续动起来）
    EST_MB = {"String.nx": 35, "Map.nx": 21267, "Mob.nx": 8100, "Npc.nx": 6700,
              "Character.nx": 1900, "Skill.nx": 15000, "Pet.nx": 200}
    cur = {"name": ""}

    def _start(name: str) -> None:
        cur["name"] = name
        if prog:
            prog(f"转换 {name}（第 {todo.index(name) + 1}/{len(todo)} 项）",
                 todo.index(name), 0.0)

    def _sub(text: str, size: int) -> None:
        if not prog or not cur["name"]:
            return
        est = EST_MB.get(cur["name"], 1000) * 1048576
        frac = min(0.98, size / est) if size > 0 else 0.0
        prog(f"转换 {cur['name']}（第 {todo.index(cur['name']) + 1}/{len(todo)} 项）· {text}",
             todo.index(cur["name"]), frac)

    if "String.nx" in todo:
        _start("String.nx")
        _cn_wz2nx(work, "String/String_000.wz", str(str_nx), [], "String", None, log,
                  sub=_sub)
    if "Map.nx" in todo:
        _start("Map.nx")
        # 地图分卷在 Map/Map/Map{n}/（两层 Map）——旧代码写成 Map/Map{n}/ 找不到卷，
        # 9 个分卷全部静默挂成空目录，Map.nx 里只剩 Map0 的 87 张平铺图
        m = [("Map/Map/Map0/_Canvas", "Map/Map/Map0/_Canvas")]
        for n in range(1, 10):
            m += [(f"Map/Map{n}", f"Map/Map/Map{n}"),
                  (f"Map/Map/Map{n}/_Canvas", f"Map/Map/Map{n}/_Canvas")]
        m += [("Map/Back", "Map/Back/Back_000.wz"), ("Map/Back/_Canvas", "Map/Back/_Canvas"),
              ("Map/Tile", "Map/Tile/Tile_000.wz"), ("Map/Tile/_Canvas", "Map/Tile/_Canvas"),
              ("Map/Obj", "Map/Obj/Obj_000.wz"), ("Map/Obj/_Canvas", "Map/Obj/_Canvas")]
        log("  Map.nx 是全量转换（含全部物件/背景位图），大约 10~40 分钟，请耐心等 …")
        _cn_wz2nx(data, "Map/Map/Map0/Map0_000.wz", str(map_nx), m, "Map", None, log,
                  sub=_sub)
    if "Mob.nx" in todo:
        _start("Mob.nx")
        # 普通怪的 WZ 卷是空的（Mob.wz 只索引事件系统），全部怪物都在 6 个
        # canvas 分片里（结构+位图一体、无外链）。基卷选 000，其余 5 片以空名
        # 挂载（= 并进 .nx 根），合成经典布局 Mob/<id>.img，nxmob 直接可用。
        m = [("", f"Mob/_Canvas/_Canvas_00{n}.wz") for n in range(1, 6)]
        log("  Mob.nx 全量转换（约 10 GB 位图，15 分钟上下）…")
        _cn_wz2nx(work, "Mob/_Canvas/_Canvas_000.wz", str(mob_nx), m, "", None, log,
                  sub=_sub)
    if "Npc.nx" in todo:
        _start("Npc.nx")
        # Npc 结构卷的 _outlink 指向 "Npc/_Canvas/..."；wz2nx 会先剥掉卷名
        # "Npc"，所以 canvas 要挂到根级 "_Canvas"，不能挂在 "Npc/_Canvas"。
        m = [("_Canvas", "Npc/_Canvas")]
        _cn_wz2nx(work, "Npc/Npc_000.wz", str(npc_nx), m, "", None, log,
                  sub=_sub, timeout=7200)
    if "Character.nx" in todo:
        _start("Character.nx")
        # 人物：基卷 Character_000.wz 是光板身体/头（000020XX / 000120XX）的结构，
        # 位图在同级 _Canvas；每个部位目录（Hair/Face/Coat/…）各有一份结构卷
        # <P>_000.wz + <P>/_Canvas 位图卷。全部以空名/部位名挂到 .nx 根，得到
        # 经典布局 Character/<id>.img 与 Character/<P>/<id>.img，nxchar 直接可用。
        m = [("_Canvas", "Character/_Canvas/_Canvas_000.wz")]
        for p in ("Hair", "Face", "Cap", "Coat", "Pants", "Longcoat",
                  "Shoes", "Glove", "Cape", "Shield", "Weapon"):
            m += [(p, f"Character/{p}/{p}_000.wz"),
                  (f"{p}/_Canvas", f"Character/{p}/_Canvas/_Canvas_000.wz")]
        log("  Character.nx 全量转换（约 1.8 GB 位图，10 分钟上下）…")
        _cn_wz2nx(work, "Character/Character_000.wz", str(char_nx), m, "", None, log,
                  sub=_sub)
    if "Skill.nx" in todo:
        _start("Skill.nx")
        # 技能：结构与位图都在 8 个 canvas 分片里（Skill.wz 本体是空壳）。基卷选
        # 000，其余 7 片空名挂载并进 .nx 根；MobSkill/Dragon/AbyssExpedition/
        # Roguelike 子卷用命名挂载（独立子树）——空名 merge 多卷时 wz2nx 的加密
        # key 推断会互相干扰（"I give up"），命名子树实测稳定。产物根下直接是
        # <职业>.img，nxskill 直接可用。
        m = [("", f"Skill/_Canvas/_Canvas_00{n}.wz") for n in range(1, 8)]
        m += [("MobSkill", "Skill/MobSkill/_Canvas/_Canvas_000.wz"),
              ("Dragon", "Skill/Dragon/_Canvas/_Canvas_000.wz"),
              ("Abyss", "Skill/AbyssExpedition/Skill/_Canvas/_Canvas_000.wz"),
              ("AbyssArchive", "Skill/AbyssExpedition/Skill/skill_archive/_Canvas/_Canvas_000.wz"),
              ("Roguelike", "Skill/Roguelike/Skill/_Canvas/_Canvas_000.wz"),
              ("RoguelikeRed", "Skill/Roguelike/Skill/Redmoon/_Canvas/_Canvas_000.wz"),
              ("RoguelikeBuff", "Skill/Roguelike/Buff/_Canvas/_Canvas_000.wz"),
              ("RoguelikeBuffRed", "Skill/Roguelike/Buff/Redmoon/_Canvas/_Canvas_000.wz")]
        log("  Skill.nx 全量转换（约 15 GB 位图，30 分钟上下）…")
        _cn_wz2nx(work, "Skill/_Canvas/_Canvas_000.wz", str(skill_nx), m, "", None, log,
                  sub=_sub, timeout=7200)
    if "Pet.nx" in todo:
        _start("Pet.nx")
        # 宠物：结构卷 Item/Pet/Pet_000.wz 的每个帧是 1x1 占位，真实位图在
        # Item/Pet/_Canvas/_Canvas_000.wz，帧上的 _outlink 指过去。位图卷挂到
        # "_Canvas"，nxpet 据此把占位帧解析成真正 PNG（含 icon 与全部动作）。
        m = [("_Canvas", "Item/Pet/_Canvas/_Canvas_000.wz")]
        _cn_wz2nx(work, "Item/Pet/Pet_000.wz", str(pet_nx), m, "", None, log,
                  sub=_sub)
    return {"started": True, "total": len(todo), "done": len(todo)}

def c_job() -> dict:
    with _lock:
        return {**_job, "log": _job["log"][-60:]}


# 怪物元数据 ---------------------------------------------------------------

# 状态图标 / 检查用假怪：WZ 里也有 boss=1 甚至几十亿血，但根本不是怪。
_NOT_MOB_IDS = ((9500000, 9500099), (9501000, 9501999))
_NOT_MOB_WORDS = ("checking elimination", "transparent item for checking")


def _mob_tier(raw_id: str, name: str, boss: int, hp: int) -> str:
    """big(大BOSS) / boss / normal。boss=1 是 WZ 官方标记；maxHP≥1000w 归大 BOSS。"""
    try:
        n = int(raw_id)
    except ValueError:
        return "normal"
    if any(lo <= n <= hi for lo, hi in _NOT_MOB_IDS):
        return "normal"
    low = (name or "").lower()
    if any(w in low for w in _NOT_MOB_WORDS):
        return "normal"
    if boss != 1:
        return "normal"
    return "big" if hp >= 10_000_000 else "boss"


def _boss_ref() -> dict:
    """静态参照表：国际服数据里 boss=1 的怪 id → [hp, level]（src/mob_boss_ref.json）。

    国服数值数据在加密的 Mob_00000.ms 里读不出来（boss/level/hp 全是 -1），
    BOSS 档位靠这张表按 id 回退。id 语义各服通用，命中即可信。
    """
    global _BOSS_REF
    if _BOSS_REF is None:
        # 源码跑在 src/ 旁；PyInstaller onefile 解包到 sys._MEIPASS 根
        cands = [Path(__file__).parent / "mob_boss_ref.json"]
        me = getattr(sys, "_MEIPASS", "")
        if me:
            cands.append(Path(me) / "mob_boss_ref.json")
        _BOSS_REF = {}
        for c in cands:
            try:
                _BOSS_REF = json.loads(c.read_text(encoding="utf-8"))
                break
            except Exception:
                continue
    return _BOSS_REF


def _mob_stat_table() -> dict[str, list]:
    """服务端怪物数值表 vendor/mobstats.json：id → [level, hp, exp, boss]。

    国服客户端 NX 里 Mob 只有贴图，等级/血量/经验全在服务端
    （MapleLifeFactory.java:142 从 wz/<id>/info 读 level）。
    scripts/gen-mobstats.py 从服务端 Odin imgdir XML 提取生成，随仓库分发。
    """
    global _MOB_STATS
    if _MOB_STATS is None:
        _MOB_STATS = {}
        try:
            _MOB_STATS = json.loads((VENDOR / "mobstats.json").read_text(encoding="utf-8"))
        except Exception:
            pass
    return _MOB_STATS


def _apply_mob_stats(items: list[dict]) -> None:
    """用服务端数值表补齐 nxmob 读不到的 level/hp/exp/boss（比 boss 参照表全）。"""
    st = _mob_stat_table()
    if not st:
        return
    for it in items:
        row = st.get(it["id"])
        if not row:
            continue
        lv, hp, exp, boss = row
        if lv > 0 and (it.get("level") or 0) <= 0:
            it["level"] = lv
        if hp > 0 and (it.get("hp") or 0) <= 0:
            it["hp"] = hp
        if exp > 0 and (it.get("exp") or 0) <= 0:
            it["exp"] = exp
        if boss and not it.get("boss"):
            it["boss"] = 1
        it["tier"] = _mob_tier(it["raw"], it["name"], it["boss"], it["hp"])


def _apply_boss_ref(items: list[dict]) -> None:
    """数据源读不到数值（hp<=0）的怪，按国际服参照表补 boss 档位/血量/等级。

    mobstats 表（服务端数值）已先补过一轮，这里只兜底表外的怪；
    已有数值的怪（数据源自带或 mobstats 已补）一律不动。
    """
    ref = _boss_ref()
    if not ref:
        return
    for it in items:
        if (it.get("hp") or 0) > 0:
            continue                      # 已有数值，不动
        hit = ref.get(it["id"])
        if not hit:
            continue
        it["boss"] = 1
        it["hp"] = hit[0]
        if (it.get("level") or 0) <= 0:
            it["level"] = hit[1]
        it["tier"] = _mob_tier(it["raw"], it["name"], it["boss"], it["hp"])


_MEMO_LOCK = threading.Lock()
_MOB_META_SLOCK = threading.Lock()     # mob_meta 首载单飞（并行导出防并发跑 nxmob）
_MOB_META_MEMO: dict = {}


def mob_meta(mobnx: Path) -> list[dict]:
    """跑 nxmob info 拿每只怪的 boss/等级/血量 + link 目标 + 自身帧数（按 mtime 缓存）。

    YOLO 批量合成每个窗口都要查这张表，反复 json.loads 几千条纯属烧 CPU ——
    磁盘缓存之上再加一层进程内 memo（key 含 mtime，换源自动失效）。"""
    cache = CACHE / f"mobinfo2_{int(mobnx.stat().st_mtime)}.json"
    mkey = str(cache)
    with _MEMO_LOCK:
        if mkey in _MOB_META_MEMO:
            return _MOB_META_MEMO[mkey]
    # 单飞（2026-11-17 并行导出）：并发首载只跑一次 nxmob，其余线程等结果，
    # 避免几个线程同时跑 nxmob / 同时写磁盘缓存
    with _MOB_META_SLOCK:
        with _MEMO_LOCK:
            if mkey in _MOB_META_MEMO:
                return _MOB_META_MEMO[mkey]
        items: list[dict] | None = None
        if cache.exists():
            try:
                items = json.loads(cache.read_text(encoding="utf-8"))
            except Exception:
                items = None
        if items is None:
            out = _run(["nxmob", "info"], _nx_dir(), timeout=300)
            items = []
            for row in csv.reader(out.splitlines()):
                if len(row) < 6 or not row[0].isdigit():
                    continue
                raw, name = row[0], row[1]
                try:
                    boss, lv, hp, exp = (int(x) for x in row[2:6])
                except ValueError:
                    boss = lv = hp = exp = 0
                link = row[6].strip().lstrip("0") if len(row) > 6 else ""
                try:
                    frames = int(row[7]) if len(row) > 7 else 0
                except ValueError:
                    frames = 0
                items.append({"raw": raw, "id": raw.lstrip("0"), "name": name,
                              "boss": boss, "level": lv, "hp": hp, "exp": exp,
                              "link": link, "frames": frames,
                              "tier": _mob_tier(raw, name, boss, hp)})
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
    # 参照表回退放在缓存之后：缓存里存的是原始值，补丁每次都生效
    _apply_mob_stats(items)   # 服务端数值表（level/hp/exp/boss，最全）
    _apply_boss_ref(items)    # 表外的 boss 再按国际服参照表兜底
    items.sort(key=lambda x: int(x["id"]))
    with _MEMO_LOCK:
        _MOB_META_MEMO.clear()        # key 已含 mtime，只留最新一份就够
        _MOB_META_MEMO[mkey] = items
    return items


def life_index(ws: Path, mapnx: Path) -> dict[str, list[dict]]:
    """全库刷怪表，反向聚合 怪id → [{mapid, name, n, mobtime}]（按 Map.nx mtime 缓存）。"""
    key = f"life:{mapnx.stat().st_mtime}"
    if _lists.get(key) == "ok":
        return _lists["life"]
    cache = CACHE / f"life_{int(mapnx.stat().st_mtime)}.json"
    idx: dict[str, list[dict]] = {}
    if cache.exists():
        try:
            idx = json.loads(cache.read_text(encoding="utf-8"))
        except Exception:
            idx = {}
    if not idx:
        out = _run(["nxmap", "life"], mapnx.parent, timeout=900)
        agg: dict[str, dict[str, dict]] = {}
        for row in csv.reader(out.splitlines()):
            if len(row) < 8 or row[2] != "m":   # 只算怪物（m），NPC(n) 不算
                continue
            kid = row[3].lstrip("0")
            mid, mname = row[0], row[1]
            try:
                mobtime = int(row[7])
            except ValueError:
                mobtime = 0
            slot = agg.setdefault(kid, {})
            e = slot.setdefault(mid, {"mapid": mid, "name": mname,
                                      "n": 0, "mobtime": 0})
            e["n"] += 1
            e["mobtime"] = max(e["mobtime"], mobtime)
        for kid, maps in agg.items():
            idx[kid] = sorted(maps.values(), key=lambda m: -m["n"])
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    _lists["life"] = idx
    _lists[key] = "ok"
    return idx


def c_mobs() -> dict:
    """全部怪物列表（图鉴/素材浏览用）：id/name/tier/level/hp/link/frames/img_ok。"""
    _need_ws()
    mobnx = _nx_dir() / "Mob.nx"
    if not mobnx.exists():
        hint = "国服数据源还没转换 Mob.nx（转换完会出现在 .cache\\cn）" \
            if _cn_mode() is not None else "先转换 Mob.wz"
        raise CliError(f"没有 Mob.nx —— {hint}", 1)
    key = f"mobs:{mobnx.stat().st_mtime}"
    if _lists.get("key") != key:
        items = mob_meta(mobnx)
        byid = {it["id"]: it for it in items}
        for it in items:
            if not it.get("name"):
                it["name"] = mob_names().get(it["id"]) or ""
            # 有图 = 自己有帧，或 link 链条终点有帧（客户端就是渲染目标怪）
            seen: set = set()
            cur, ok = it, False
            for _ in range(5):
                if cur["id"] in seen:
                    break
                seen.add(cur["id"])
                if cur.get("frames", 0) > 0:
                    ok = True
                    break
                cur = byid.get(cur.get("link") or "")
                if not cur:
                    break
            it["img_ok"] = ok
        _lists.update(key=key, mobs=items)
    return {"mobs": _lists["mobs"]}


def c_mob_maps(kid: str) -> dict:
    """这只怪自然刷新在哪些地图（life 反向聚合）。"""
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists():
        raise CliError("没有 Map.nx —— 先转换地图数据", 1)
    idx = life_index(mapnx.parent, mapnx)
    return {"maps": idx.get(kid.lstrip("0"), [])}


def c_mobmaps() -> dict:
    """有怪的地图清单（life 索引再反转）：[{id,name,mobs:[怪id]}]，战斗页限定地图抽怪。"""
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists():
        raise CliError("没有 Map.nx —— 先转换地图数据", 1)
    k2 = f"mobmaps:{int(mapnx.stat().st_mtime)}"
    if _lists.get("mobmaps_key") != k2:
        idx = life_index(mapnx.parent, mapnx)
        maps: dict[str, dict] = {}
        for kid, rows in idx.items():
            for m in rows:
                e = maps.setdefault(m["mapid"], {"id": m["mapid"], "name": m["name"],
                                                 "mobs": set(), "n": 0})
                e["mobs"].add(kid)
                e["n"] += m["n"]
        out = sorted(maps.values(), key=lambda m: int(m["id"]) if m["id"].isdigit() else 0)
        for e in out:
            e["mobs"] = sorted(e["mobs"], key=lambda s: int(s) if s.isdigit() else 0)
        _lists.update(mobmaps_key=k2, mobmaps=out)
    return {"maps": _lists.get("mobmaps", [])}


def c_maps() -> dict:
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists():
        if _cn_mode() is not None:
            raise CliError("国服数据还没转换：先在工作区卡片点「转换」生成 .cache\\cn\\Map.nx", 1)
        raise CliError("工作区里没有 Map.nx —— 先转换 Map.wz", 1)
    key = f"maps:{mapnx.stat().st_mtime}"
    if _lists.get("key") != key:
        # 全量国服 Map.nx：Map0 的图平铺在 Map/ 下（Map//<id>.img），
        # Map1..Map9 的图在 Map/<shard>/<id>.img；一次 depth=1 扫描全部拿到。
        out = _run(["nxscan", "Map", "", "1"], mapnx.parent, timeout=600)
        ids: list[str] = []
        for ln in out.splitlines():
            m = re.match(r"^Map/+(?:Map\d+/)?(\d{9})\.img \[", ln)
            if m:
                ids.append(m.group(1))
        ids = sorted(set(ids))
        # 「有怪的图」：life 反向聚合里出现过的 mapid（只算 m=mob，npc 不算）
        life = life_index(mapnx.parent, mapnx)
        life_maps = sorted({m["mapid"] for rows in life.values() for m in rows})
        # 地图列表和怀旧服同款：id + 中文名；info 表同时提供 lvLimit 兜底
        info = _map_info_records()
        rows = [{"id": mid,
                 "name": (info.get(mid) or {}).get("name", ""),
                 "street": (info.get(mid) or {}).get("street", ""),
                 "desc": ""} for mid in ids]
        _lists.update(key=key, maps=ids, map_rows=rows, life_maps=life_maps,
                      mob_lv=_map_lv_table(life))
    return {"maps": _lists.get("map_rows", _lists["maps"]),
            "life_maps": _lists.get("life_maps", []),
            "mob_lv": _lists.get("mob_lv", {})}


# 图片找图 --------------------------------------------------------------------
# 粘贴一张游戏截图（或直接截小地图），和全库地图的 miniMap/canvas 做模板匹配，
# 找出它对应哪张地图。索引由 `nxmap mini-all` 一次建好（.cache/minimap/）。

MMIDX = CACHE / "minimap"
MMAUTO = MMIDX / "auto.meta.json"      # 兜底小地图的完成戳（绑 Map.nx mtime）
_mmauto_lock = threading.Lock()
_mmauto: dict = {"running": False, "done": 0, "total": 0}
_mmjob: dict = {"running": False, "error": "", "done": 0, "total": 0}
_mm_lock = threading.Lock()


def _minimap_ready() -> bool:
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists():
        raise CliError("没有 Map.nx —— 先转换地图数据", 1)
    meta = MMIDX / "index.meta.json"
    if not (MMIDX / "index.json").exists() or not meta.exists():
        return False
    try:
        return json.loads(meta.read_text(encoding="utf-8")).get("mtime") \
            == mapnx.stat().st_mtime
    except (OSError, ValueError):
        return False


def _minimap_build() -> None:
    """后台线程：mini-all 全库导小地图（直接写 .cache/minimap，旧目录整体挪进 trash）。

    这一步是「一次性解压」：把 Map.nx 里 14000+ 张 canvas 全部落成 PNG 目录，
    之后所有找图都只读这个目录 + 签名索引，不再碰 23GB 的 Map.nx。
    用非阻塞锁防重入（服务启动预热、转换完自动预热、首次搜索兜底可能同时来）。
    """
    if not _mm_lock.acquire(blocking=False):
        return
    nxdir = _nx_dir()
    # 进度条分母：优先用旧索引的张数（14449）；全新安装时退而用全库传送门表的
    # 行数估（略大于真实张数，进度停在 ~95% 再跳满，总比无限转圈强）。
    total = 0
    try:
        total = len(json.loads((MMIDX / "index.json").read_text(encoding="utf-8")))
    except Exception:                          # noqa: BLE001
        try:
            with open(CACHE / "portals.csv", encoding="utf-8") as f:
                total = sum(1 for _ in f) - 1
        except Exception:                       # noqa: BLE001
            total = 0
    prog = MMIDX / "_progress"
    _mmjob.update(running=True, error="", done=0, total=total, stage="清理旧索引")
    try:
        # 旧目录整体改名扔进 .cache/trash（目录 rename 是元数据操作，1.4 万文件也是秒级），
        # 绝不逐文件删——实测 19 个/秒还会被批量删除保护拦下。
        if MMIDX.exists():
            drop_dir(MMIDX)
            _mmjob["stage"] = "清理旧索引"
        MMIDX.mkdir(parents=True, exist_ok=True)
        _mmjob["stage"] = "解压小地图"
        # 进度不走进程输出：Windows 下管道是全缓冲的，进度会憋到进程退出才吐出来
        # （std::cerr / fprintf+fflush / os.read 全试过一样）。nxmap 自己写计数文件。
        proc = subprocess.Popen(
            [str(BIN / "nxmap.exe"), "mini-all", str(MMIDX)], cwd=str(nxdir),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while proc.poll() is None:
            try:
                _mmjob["done"] = int(prog.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                pass
            time.sleep(0.3)
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"nxmap mini-all 失败（exit {rc}）")
        if _mmjob["total"] > 0:
            _mmjob["done"] = _mmjob["total"]        # 收尾：进度条先补满再进签名阶段
        (MMIDX / "index.meta.json").write_text(
            json.dumps({"mtime": (nxdir / "Map.nx").stat().st_mtime}), encoding="utf-8")
        if total <= 0:
            _mmjob["total"] = _mmjob["done"]
        _mmjob["error"] = ""
        # 顺手把识别索引也建好（每张小地图压成 64×64 签名），
        # 这样第一次「找图」不用再等一次全库解码
        _thumbs_build(progress=True)
        _mmjob["stage"] = ""
    except Exception as exc:                   # noqa: BLE001
        _mmjob["error"] = str(exc)
    finally:
        try:
            prog.unlink()
        except OSError:
            pass
        _mmjob["running"] = False
        _mm_lock.release()


def minimap_warmup(delay: float = 0.0) -> None:
    """后台预热小地图库：数据源在、索引不在/过期就悄悄建好（不阻塞请求）。

    以前是等用户第一次点「找图」才在请求线程里开始解压，他要干等一分钟；
    现在服务启动后、数据转换完成后都主动预热一次，用户点的时候一般已经好了。
    """
    def run() -> None:
        if delay > 0:
            time.sleep(delay)
        try:
            if not _minimap_ready():
                _minimap_build()               # 全库索引不在/过期：先建
            if _minimap_fallback_stale():
                _minimap_fallback_build()      # 退化 canvas 的兜底图：补建
        except CliError:                       # 没有 Map.nx：还没转换，不用建
            return
        except Exception:                      # noqa: BLE001
            return

    threading.Thread(target=run, daemon=True).start()


# 退化 canvas 的兜底小地图 -----------------------------------------------------
# WZ 里约 0.4%（63/14449）的图 miniMap/canvas 是 1×1 占位（老彩虹岛屋内景等），
# 客户端进这些图同样只有名字条。给找图索引和 HUD 补一张自动生成的：
#   canvas 尺寸 = miniMap w/h ÷ 2^mag，内容 = 无背景渲染图缩到 1/2^mag 后
#   贴在 (minx+centerX, miny+centerY) / 2^mag 处 —— canvas 覆盖的世界矩形是
#   [-centerX, -centerX+w] × [-centerY, -centerY+h]（UIMiniMap.cpp 的
#   (世界+center)/2^mag 反推），标记只画 pt=2 传送口，黑底。


def _minimap_fallback_stale() -> bool:
    """兜底小地图：没建过 / Map.nx 换过 / 全库索引还没建，都不用做或重做。"""
    try:
        mapnx = _nx_dir() / "Map.nx"
        if not mapnx.exists() or not (MMIDX / "index.json").exists():
            return False
        if not MMAUTO.exists():
            return True
        return json.loads(MMAUTO.read_text(encoding="utf-8")).get("mtime") \
            != mapnx.stat().st_mtime
    except Exception:                          # noqa: BLE001
        return False


def _minimap_fallback_one(mid: str, tmp: Path) -> bool:
    """一张图的兜底小地图 → MMIDX/<id>.png。成功返回 True。"""
    from PIL import Image, ImageDraw
    outdir = tmp / mid
    _run(["nxmap", mid, str(outdir)], _nx_dir(), timeout=300)
    mjp = outdir / "map.json"
    if not mjp.exists():
        return False
    mj = json.loads(mjp.read_text(encoding="utf-8"))
    mm = mj.get("miniMap") or {}
    if not mm.get("w") or not mm.get("h"):
        return False
    R = _render_mod()
    minx, miny, bw, bh = R.map_bounds(mj)
    if bw <= 0 or bh <= 0:
        return False
    pv = R.render_file(str(outdir), str(outdir / "nobg.png"),
                       no_bg=True, max_width=None, pad=40)
    scale = 2.0 ** float(mm.get("mag", 0) or 0)
    cx, cy = float(mm.get("centerX", 0) or 0), float(mm.get("centerY", 0) or 0)
    cw, ch = max(1, round(mm["w"] / scale)), max(1, round(mm["h"] / scale))
    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 255))       # 黑底
    pad = (pv.width - round(bw)) / 2.0          # 渲染器四周的 pad（默认 40）
    if pad < 0 or pv.width <= 2 * pad or pv.height <= 2 * pad:
        return False
    content = pv.crop((round(pad), round(pad),
                       round(pad) + round(bw), round(pad) + round(bh)))
    small = content.resize((max(1, round(bw / scale)), max(1, round(bh / scale))),
                           Image.LANCZOS)
    canvas.alpha_composite(small, (round((minx + cx) / scale),
                                   round((miny + cy) / scale)))
    dr = ImageDraw.Draw(canvas)
    for p in mj.get("portal", []):
        if p.get("pt") != 2:
            continue
        # 传送门坐标是脚底点，直接画会正压在地面线上、和地形边缘糊在一起：
        # 统一上移 3px（用户 2026-11-08 定的观感）。
        x, y = (p["x"] + cx) / scale, (p["y"] + cy) / scale - 3
        dr.ellipse([x - 2, y - 2, x + 2, y + 2], outline=(64, 160, 255, 255), width=1)
    canvas.save(MMIDX / f"{mid}.png")
    return True


def _minimap_fallback_build() -> None:
    """全库扫 index.json 里 cw≤1 的退化 canvas，逐张生成兜底小地图。

    慢活（每张 = nxmap 全量导出 + 无背景渲染，几十秒到几分钟的总耗时）：
    后台线程跑，单张失败就跳过（payload 里兜底图不存在时回落到 1×1 原图）。
    全部做完写 auto.meta.json 戳 + 重建识别签名（把 1×1 的全 0 签名换掉）。
    """
    if not _mmauto_lock.acquire(blocking=False):
        return
    tmp = CACHE / "minimap-auto.building"
    try:
        if tmp.exists():
            drop_dir(tmp)
        tmp.mkdir(parents=True)
        index = json.loads((MMIDX / "index.json").read_text(encoding="utf-8"))
        deg = [mid for mid, e in index.items() if (e.get("cw") or 0) <= 1]
        _mmauto.update(running=True, done=0, total=len(deg))
        done = 0
        for i, mid in enumerate(deg):
            try:
                if _minimap_fallback_one(mid, tmp):
                    index[mid]["auto"] = 1
                    done += 1
            except Exception:                  # noqa: BLE001
                pass                           # 单张失败不影响其它
            _mmauto["done"] = i + 1
        (MMIDX / "index.json").write_text(json.dumps(index), encoding="utf-8")
        MMAUTO.write_text(
            json.dumps({"mtime": (_nx_dir() / "Map.nx").stat().st_mtime,
                        "auto": done, "total": len(deg)}), encoding="utf-8")
        _thumbs_build()                        # 全 0 签名换成真图签名
    except Exception as exc:                   # noqa: BLE001
        _mmjob["error"] = str(exc)
    finally:
        _mmauto.update(running=False)
        _mmauto_lock.release()


# 小地图识别索引 --------------------------------------------------------------
# index.json 是「目录」：map id → 小地图 PNG 路径；真搜索时逐张 imread 14451 张
# 要 10 秒以上（冷缓存更久）。所以在目录之上再叠一层「识别索引」：
# 每张 PNG 压成 64×64 灰度、按自身均值/标准差归一化，存成 int8 矩阵
# （14451×64×64 ≈ 59MB）。搜索时先做一次矩阵乘打分粗筛，只有候选才读原图
# 做精确模板匹配 —— 索引常驻内存，每次搜索 1 秒内。
THUMB_PX = 64
THUMBS_NPZ = MMIDX / "thumbs.npz"
_thumbs: dict = {"state": None, "building": False}


def _thumbs_stale() -> bool:
    """签名索引不存在 / 与当前小地图索引不同源（Map.nx 换过）。"""
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists() or not THUMBS_NPZ.exists():
        return True
    try:
        with np.load(THUMBS_NPZ, allow_pickle=False) as z:
            return float(z["mtime"]) != mapnx.stat().st_mtime
    except Exception:
        return True


def _thumb_one(mid: str):
    """一张小地图 → 64×64 归一化 int8 签名（纯色图留全 0：能进候选但分数为 0）。"""
    g = cv2.imread(str(MMIDX / f"{mid}.png"), cv2.IMREAD_GRAYSCALE)
    if g is None:
        return None
    t = cv2.resize(g, (THUMB_PX, THUMB_PX),
                   interpolation=cv2.INTER_AREA).astype(np.float32)
    t -= t.mean()
    std = float(t.std())
    if std >= 1e-3:
        t = np.clip(t / std * 127.0, -127, 127)
    else:
        t = np.zeros_like(t)
    return t.astype(np.int8)


def _thumbs_build(progress: bool = False) -> None:
    """把每张小地图压成 64×64 归一化签名，存 thumbs.npz（约 59MB）。

    cv2.imread 解码时会放 GIL，8 线程并行比串行快 4 倍左右
    （14449 张：12.4s → 3s 上下）。
    """
    if cv2 is None or np is None:
        return
    if _thumbs["building"]:
        return
    _thumbs["building"] = True
    try:
        index = json.loads((MMIDX / "index.json").read_text(encoding="utf-8"))
        mapnx = _nx_dir() / "Map.nx"
        mids = sorted(index.keys())
        if progress:                       # 14k 张解码要一分钟，不能让进度条空转
            _mmjob["stage"] = "生成找图签名"
            _mmjob["done"] = 0
            _mmjob["total"] = len(mids)
        with ThreadPoolExecutor(max_workers=8) as ex:
            rows = []
            for i, t in enumerate(ex.map(_thumb_one, mids)):
                rows.append(t)
                if progress and (i % 200) == 0:
                    _mmjob["done"] = i + 1
        arr = np.zeros((len(mids), THUMB_PX, THUMB_PX), dtype=np.int8)
        kept: list[str] = []
        for mid, t in zip(mids, rows):
            if t is None:
                continue
            arr[len(kept)] = t
            kept.append(mid)
        tmp = MMIDX / "thumbs.npz.tmp"
        with open(tmp, "wb") as f:
            np.savez_compressed(f, mids=np.array(kept), thumbs=arr[:len(kept)],
                                mtime=np.float64(mapnx.stat().st_mtime))
        os.replace(tmp, THUMBS_NPZ)
        if progress:
            _mmjob["done"] = _mmjob["total"]
        _thumbs["state"] = None        # 让下一次 _thumbs_load 重新读盘
    except Exception:                  # noqa: BLE001
        pass                           # 建不出来就退回「全库逐张扫」的老路径
    finally:
        _thumbs["building"] = False


def _thumbs_load():
    """返回 (mids, float32 签名矩阵)；未就绪返回 None（后台建，下次再用）。"""
    if cv2 is None or np is None:
        return None
    try:
        map_mtime = (_nx_dir() / "Map.nx").stat().st_mtime
    except OSError:
        return None
    st = _thumbs["state"]
    if st is not None and st["mtime"] == map_mtime:
        return st["mids"], st["arr"]
    if _thumbs_stale():
        if not _thumbs["building"]:
            threading.Thread(target=_thumbs_build, daemon=True).start()
        return None
    try:
        with np.load(THUMBS_NPZ, allow_pickle=False) as z:
            st = {"mtime": float(z["mtime"]), "mids": z["mids"],
                  "arr": z["thumbs"].astype(np.float32)}
    except Exception:                  # noqa: BLE001
        return None
    _thumbs["state"] = st
    return st["mids"], st["arr"]


def c_map_imgindex() -> dict:
    return {"building": _mmjob["running"], "ready": _minimap_ready(),
            "thumbs": bool(_thumbs["state"] is not None) or not _thumbs_stale(),
            "error": _mmjob["error"],
            "auto": {"running": _mmauto["running"], "done": _mmauto["done"],
                     "total": _mmauto["total"]}}


def _mm_score_one(qg, cg) -> tuple[float, float] | None:
    """查询图 vs 一张 canvas：先按面积比把 canvas 缩到和查询同尺度，再双向匹配。

    为什么不再用「尺寸比例打折」：截图可能是被 DPI/窗口缩放过的，比 canvas 大；
    旧算法对这种图乘 0.667 惩罚，反而让长得像的别的图排前面——实测放大 1.5×
    的截图会直接搜不到正确地图。现在用 f = sqrt(查询面积/canvas 面积) 把 canvas
    归一到查询尺度，两边尺寸自然吻合，无需惩罚；长宽比不一致的候选会落到「一边
    大一边小」的空中区间，直接判 None 淘汰。
    """
    qh, qw = qg.shape
    ch, cw = cg.shape
    if qh < 2 or qw < 2 or ch < 2 or cw < 2:
        return None
    f = math.sqrt((qw * qh) / float(cw * ch))
    nw = max(1, int(round(cw * f)))
    nh = max(1, int(round(ch * f)))
    if nw < 2 or nh < 2:
        return None
    c2 = cv2.resize(cg, (nw, nh),
                    interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_LINEAR)
    if nh <= qh and nw <= qw:              # canvas 落在截图里（整窗截图 / 缩小的画布）
        raw = float(cv2.matchTemplate(qg, c2, cv2.TM_CCOEFF_NORMED).max())
    elif nh >= qh and nw >= qw:            # 截的是画布的一部分（小地图被窗口裁掉）
        raw = float(cv2.matchTemplate(c2, qg, cv2.TM_CCOEFF_NORMED).max())
    else:
        return None                        # 长宽比差太多，不是同一张图
    return raw, raw


def c_map_imgsearch(image: str) -> dict:
    """image = base64（可带 data:image/...;base64, 前缀）的截图，返回 top 匹配。"""
    if cv2 is None or np is None:
        raise CliError("缺依赖：先跑 python scripts\\deps.py（依赖装在 .pylibs\\ 里）", 1)
    if not _minimap_ready():
        # 小地图库还没解出来（正常情况启动时就预热过了）：后台补建，这次让前端轮询
        minimap_warmup()
        return {"building": True}
    raw_b64 = image.split(",", 1)[-1] if image.startswith("data:") else image
    buf = np.frombuffer(base64.b64decode(raw_b64), dtype=np.uint8)
    q = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if q is None:
        raise CliError("图片解析失败 —— 确认粘贴的是截图", 2)
    qg = cv2.cvtColor(q, cv2.COLOR_BGR2GRAY)
    index = json.loads((MMIDX / "index.json").read_text(encoding="utf-8"))

    # 第一级：识别索引粗筛。每条候选自带 64×64 归一化签名，
    # 一次矩阵乘就打完 14451 张的分（毫秒级），只留前 500 进精匹配。
    th = _thumbs_load()
    if th is None:
        return {"building": True}      # 索引还在建，前端轮询
    mids, arr = th
    q64 = cv2.resize(qg, (THUMB_PX, THUMB_PX),
                     interpolation=cv2.INTER_AREA).astype(np.float32)
    q64 -= q64.mean()
    qn = float(q64.std())
    if qn < 1e-3:
        raise CliError("截图几乎是纯色（没有可识别的地形），换一张小地图截图", 2)
    q64 /= qn
    coarse = arr.reshape(len(mids), -1) @ q64.reshape(-1)
    top = np.argsort(coarse)[::-1][:500]
    cand_mids = [str(mids[i]) for i in top]

    # 第二级：只对候选解密原图做同尺度双向模板匹配（多线程并行解码+匹配）
    def scan(mid: str):
        cg = cv2.imread(str(MMIDX / f"{mid}.png"), cv2.IMREAD_GRAYSCALE)
        if cg is None:
            return None
        r = _mm_score_one(qg, cg)
        if not r:
            return None
        f = math.sqrt((qg.shape[1] * qg.shape[0]) / float(cg.shape[1] * cg.shape[0]))
        return [r[0], r[1], mid, round(f, 2)]

    with ThreadPoolExecutor(max_workers=8) as ex:
        cand = [c for c in ex.map(scan, cand_mids) if c]
    cand.sort(reverse=True)

    out = []
    for score, raw, mid, s in cand[:9]:
        meta = index[mid]
        out.append({"id": mid, "score": round(score, 3), "scale": s,
                    "name": meta.get("name") or "", "street": meta.get("street") or "",
                    "w": meta.get("cw"), "h": meta.get("ch"),
                    "thumb": f"/preview/minimap/{mid}.png"})
    return {"building": False, "results": out}


# 怀旧服（mxdclassic）小地图库 -------------------------------------------------
# 用户玩的怀旧服是 Unity 重制客户端，数据在 mxdclassic\...\StreamingAssets\aa\w\*.bundle。
# 游戏内左上角小地图 = 包里 spritesheet atlas 上的 miniMap/canvas 素材缩放显示
# （2026-11-09 用「勇士部落东入口」实测：canvas 101040000 与游戏画面 0.767 强匹配）。
# 库 = 把 canvas 按 alpha 裁剪提取成透明 PNG（.cache\minimap-cls\），找图走多尺度匹配
# （游戏里显示倍率不固定，和现代版的单尺度匹配不同）。
# 地图名是本地就有的：json_a2909* 包的 TextAsset「Map」（204KB JSON，1838 张，
# streetName/mapName/mapDesc/ObjectName）——早先「名字由服务器下发」的判断是错的。

CLS_MMIDX = CACHE / "minimap-cls"
CLS_MASKS = CLS_MMIDX / "masks"
CLS_THUMBS_NPZ = CLS_MMIDX / "thumbs.npz"


def _cls_adapter_stamp() -> str:
    """客户端格式适配层与插件的联合指纹，插件变化后自动淘汰旧缓存。"""
    from vendor.cls_adapter import adapter_fingerprint
    return adapter_fingerprint()
CLS_SIGVER = 4                              # 签名算法版本：4=填 UI 底色（3=多视口，2=底部视口，1=整张）
CLS_VIEWPORTS = 3                           # 镜头跟随人物，签名按三个视口窗口各存一份
CLS_BG = 63                                 # 怀旧服小地图 UI 背景板灰度（游戏截图实测）
CLS_NAMES = CLS_MMIDX / "names.json"          # 地图名表缓存（带 json 包 mtime 戳）
_clsjob: dict = {"running": False, "error": "", "done": 0, "total": 0, "stage": ""}
_cls_lock = threading.Lock()
_cls_thumbs: dict = {"state": None, "building": False}
_cls_names_state: dict = {"state": None}


def _cls_w_dir() -> Path | None:
    """怀旧服客户端的 Addressables 目录（…\\aa），工作区选 mxdclassic / 安装根都行。"""
    if _ws is None:
        return None

    def ok(p: Path) -> bool:
        w = p / "w"
        if not w.is_dir():
            return False
        return next(w.glob("spritesheet_*.bundle"), None) is not None

    rel = Path("Maplestory_Classic_Data") / "StreamingAssets" / "aa"
    cands = [_ws / rel, _ws / "mxdclassic" / rel]
    up = _ws
    for _ in range(3):                      # 覆盖选安装根 / mxd 的情况
        up = up.parent
        if up == up.parent:
            break
        cands.append(up / "mxdclassic" / rel)
    for c in cands:
        if ok(c):
            return c
    return None


def _cls_ready() -> bool:
    """库建好了且来源 bundle 没变（客户端更新后自动过期）。"""
    try:
        meta = json.loads((CLS_MMIDX / "index.meta.json").read_text(encoding="utf-8"))
        b = Path(meta["bundle"])
        return (CLS_MMIDX / "index.json").is_file() and CLS_THUMBS_NPZ.is_file() \
            and b.is_file() and b.stat().st_mtime == meta.get("mtime") \
            and b.stat().st_size == meta.get("size") \
            and meta.get("adapter") == _cls_adapter_stamp()
    except (OSError, ValueError, KeyError):
        return False


def _cls_state() -> dict:
    w = _cls_w_dir()
    ready = _cls_ready()
    n = 0
    if w is not None and ready:
        try:
            n = len(json.loads((CLS_MMIDX / "index.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            n = 0
    return {"dir": str(w) if w else None, "ready": ready, "count": n,
            "building": _clsjob["running"]}


def _wzjs_state() -> dict:
    """怀旧服大图库（WZJS 1750 张）状态：数据源面板行 + 「需要重建」判定。

    stale=True 表示建过（built.json 里有 ids）但现在不就绪——多半是客户端
    更新了 Unity 数据包；「⬇ 转换缺失数据」会把它当缺失项一并重建。
    """
    w = _cls_w_dir()
    ready = _wzjs_ready()
    built: dict = {}
    if w is not None:
        try:
            built = json.loads(WZJS_BUILT.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            built = {}
    return {"dir": str(w) if w else None, "ready": ready,
            "stale": bool(built.get("ids")) and not ready,
            "count": len(built.get("ids") or []),
            "building": _wzjsjob["running"]}


def _cls_names() -> dict:
    """怀旧服地图名表：去掉前导零的 mapid → {street, name, desc}。

    名字在本地 json_a2909* 包的 TextAsset「Map」里（204KB JSON，1838 张）。
    包名哈希会随客户端更新变，所以扫 json_*.bundle 找 TextAsset 名叫 Map 的那个；
    结果按所有 json 包的最新 mtime 打戳缓存到 .cache\\minimap-cls\\names.json。
    """
    w = _cls_w_dir()
    if w is None:
        return {}
    try:
        stamp = f"{max(p.stat().st_mtime for p in (w / 'w').glob('json_*.bundle'))}:{_cls_adapter_stamp()}"
    except ValueError:
        return {}
    st = _cls_names_state["state"]
    if st is not None and st["stamp"] == stamp:
        return st["maps"]
    try:
        raw = json.loads(CLS_NAMES.read_text(encoding="utf-8"))
        if raw.get("stamp") == stamp:
            maps = raw.get("maps") or {}
            _cls_names_state["state"] = {"stamp": stamp, "maps": maps}
            return maps
    except (OSError, ValueError):
        pass
    try:
        import UnityPy
        from vendor.cls_adapter import load_bundle
    except ImportError:
        return {}
    for b in sorted((w / "w").glob("json_*.bundle")):
        try:
            env = load_bundle(b, source_dir=w / "w")
        except Exception:                    # noqa: BLE001
            continue
        for o in env.objects:
            if o.type.name != "TextAsset":
                continue
            try:
                d = o.read()
            except Exception:                # noqa: BLE001
                continue
            if getattr(d, "m_Name", "") != "Map":
                continue
            s = d.m_Script
            if isinstance(s, str):
                s = s.encode("utf-8", "surrogateescape")
            try:
                j = json.loads(s.decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(j, dict) or not any(
                    isinstance(v, dict) and "mapName" in v for v in list(j.values())[:20]):
                continue
            maps: dict[str, dict] = {}
            for k, v in j.items():
                if not isinstance(v, dict):
                    continue
                maps[k.lstrip("0") or "0"] = {
                    "street": v.get("streetName") or "",
                    "name": v.get("mapName") or "",
                    "desc": v.get("mapDesc") or "",
                }
            try:
                CLS_MMIDX.mkdir(parents=True, exist_ok=True)
                tmp = CLS_NAMES.with_suffix(".tmp")
                tmp.write_text(json.dumps({"stamp": stamp, "maps": maps}, ensure_ascii=False),
                               encoding="utf-8")
                os.replace(tmp, CLS_NAMES)
            except OSError:
                pass
            _cls_names_state["state"] = {"stamp": stamp, "maps": maps}
            return maps
    return {}


CLS_TABLES = CLS_MMIDX / "tables.json"        # 怀旧服 Mob/Skill 名单缓存（带 json 包 mtime 戳）
_cls_tables_state: dict = {"state": None}


def _cls_tables() -> dict:
    """怀旧服实装名单：TextAsset「Mob」1395 只 /「Skill」737 个的 key 集合。

    key 是去前导零的 id（和 Map 名字表同款约定）。给 WebUI 的「怀旧服」筛选用：
    现代素材库是超集，按这份名单过滤出怀旧服真正有的怪/技能。同样按所有
    json 包的最新 mtime 打戳缓存到 .cache\\minimap-cls\\tables.json。
    """
    empty = {"mob": [], "skill": []}
    w = _cls_w_dir()
    if w is None:
        return empty
    try:
        stamp = f"{max(p.stat().st_mtime for p in (w / 'w').glob('json_*.bundle'))}:{_cls_adapter_stamp()}"
    except ValueError:
        return empty
    st = _cls_tables_state["state"]
    if st is not None and st["stamp"] == stamp:
        return st["tables"]
    try:
        raw = json.loads(CLS_TABLES.read_text(encoding="utf-8"))
        if raw.get("stamp") == stamp:
            tables = {"mob": raw.get("mob") or [], "skill": raw.get("skill") or []}
            _cls_tables_state["state"] = {"stamp": stamp, "tables": tables}
            return tables
    except (OSError, ValueError):
        pass
    try:
        import UnityPy
        from vendor.cls_adapter import load_bundle
    except ImportError:
        return empty
    found: dict[str, list[str]] = {}
    for b in sorted((w / "w").glob("json_*.bundle")):
        try:
            env = load_bundle(b, source_dir=w / "w")
        except Exception:                      # noqa: BLE001
            continue
        for o in env.objects:
            if o.type.name != "TextAsset":
                continue
            try:
                d = o.read()
            except Exception:                  # noqa: BLE001
                continue
            nm = getattr(d, "m_Name", "")
            if nm not in ("Mob", "Skill"):
                continue
            s = d.m_Script
            if isinstance(s, str):
                s = s.encode("utf-8", "surrogateescape")
            try:
                j = json.loads(s.decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError):
                continue
            ids = sorted(k for k in j
                         if isinstance(k, str) and k.isdigit() and len(k) >= 3)
            if len(ids) < 50:                  # 太小的不是名单表（防同名小 TextAsset 误伤）
                continue
            found[nm.lower()] = ids
        if len(found) >= 2:
            break
    tables = {"mob": found.get("mob", []), "skill": found.get("skill", [])}
    try:
        CLS_MMIDX.mkdir(parents=True, exist_ok=True)
        tmp = CLS_TABLES.with_suffix(".tmp")
        tmp.write_text(json.dumps({"stamp": stamp, **tables}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, CLS_TABLES)
    except OSError:
        pass
    _cls_tables_state["state"] = {"stamp": stamp, "tables": tables}
    return tables


CLS_ITEMNAMES = CLS_MMIDX / "itemnames.json"   # 怀旧服道具名表缓存（带 json 包 mtime 戳）
_cls_items_state: dict = {"state": None}


def _cls_itemnames() -> dict:
    """怀旧服道具名表（中文）：去前导零 itemid → name。

    源 = json_a2909* 包的 TextAsset「Item」（17298 条）。图鉴/掉落显示用的
    vendor/itemnames.json 来自服务端 String.wz 是英文的；用户实际玩的怀旧服
    名字是中文——道具名优先取这里，取不到再退英文。
    """
    w = _cls_w_dir()
    if w is None:
        return {}
    try:
        stamp = f"{max(p.stat().st_mtime for p in (w / 'w').glob('json_*.bundle'))}:{_cls_adapter_stamp()}"
    except ValueError:
        return {}
    st = _cls_items_state["state"]
    if st is not None and st["stamp"] == stamp:
        return st["names"]
    try:
        raw = json.loads(CLS_ITEMNAMES.read_text(encoding="utf-8"))
        if raw.get("stamp") == stamp:
            names = raw.get("names") or {}
            _cls_items_state["state"] = {"stamp": stamp, "names": names}
            return names
    except (OSError, ValueError):
        pass
    names: dict[str, str] = {}
    try:
        import UnityPy
        from vendor.cls_adapter import load_bundle
    except ImportError:
        return names
    for b in sorted((w / "w").glob("json_*.bundle")):
        try:
            env = load_bundle(b, source_dir=w / "w")
        except Exception:                    # noqa: BLE001
            continue
        for o in env.objects:
            if o.type.name != "TextAsset":
                continue
            try:
                d = o.read()
            except Exception:                # noqa: BLE001
                continue
            if getattr(d, "m_Name", "") != "Item":
                continue
            s = d.m_Script
            if isinstance(s, str):
                s = s.encode("utf-8", "surrogateescape")
            try:
                j = json.loads(s.decode("utf-8-sig"))
            except (ValueError, UnicodeDecodeError):
                continue
            cand = {k: (v.get("name") or "")
                    for k, v in j.items()
                    if isinstance(k, str) and k.isdigit()
                    and isinstance(v, dict)}
            if len(cand) > len(names):       # 取最大的那张（防同名小表误伤）
                names = cand
        if len(names) > 10000:
            break
    try:
        CLS_MMIDX.mkdir(parents=True, exist_ok=True)
        tmp = CLS_ITEMNAMES.with_suffix(".tmp")
        tmp.write_text(json.dumps({"stamp": stamp, "names": names}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, CLS_ITEMNAMES)
    except OSError:
        pass
    _cls_items_state["state"] = {"stamp": stamp, "names": names}
    return names


# ── 怀旧服 WZJS 大图库（1750 张地图 → 可渲染 map_dir）────────────────────
# json_573635e1*.bundle 的 WZJS 地图对象 + Obj/Tile/Back 分类页，配上
# spritesheet 注册表，由 vendor/clsmap.py 转成 .cache\wzjs-map\<id>\
# （map.json + img\），与 nxmap 产物同构 —— 预览/窗口导出/小地图 HUD/
# 怪物叠加全链路复用。数据正确性已对照经典服务端 XML 验证：非新手岛
# 样本 foothold/portal 100% 一致（000000000/10000/20000 差异是重制版
# 重设计教程岛，多出 tutorial*/adviceMap portal）。
WZJS_MAP = CACHE / "wzjs-map"
WZJS_VER = 2                             # 图库格式版本（2 = atlas_idx 裸 int + inlink 表）
# map.json 语义版本（与贴图无关，只升级它时全库重转 map.json、贴图保持不动）：
#   2 = tile 的 z 取瓦片图节点（客户端 Tile.cpp: z = dsrc["z"] → zM），
#       同层 tile/obj 按 z 归并绘制（原来 tile z 恒 0 且后画，地面盖住物件）
WZJS_MVER = 2
WZJS_REG = WZJS_MAP / "registry.json.gz"     # spritesheet 注册表（带来源戳）
# 注册表语义版本（独立于贴图版本：升级它只重建注册表，不重转地图）：
#   2 = inlink 前缀从 ("Map/",) 扩到 ("Map/", "Item/", "Mob/")——
#       掉落物图标（Item/Consume/0200 里 02000000 红药水等）走的是 inlink 表
WZJS_REGVER = 2
WZJS_BUILT = WZJS_MAP / "built.json"         # {stamp, ver, ids, errs}（断点续跑）
PORTAL_SHEET = CACHE / "portal" / "portal-sheet.png"  # 客户端传送门动画精灵图
_wzjsjob: dict = {"running": False, "error": "", "done": 0, "total": 0, "stage": ""}
_wzjs_lock = threading.Lock()

# ── 怀旧服素材目录（人物 / 怪物 / 宠物 / 技能 / 特效）──────────────────
# 和国服 .nx 完全独立：直接读怀旧服 spritesheet + json 包，转换阶段只写紧凑
# 目录，实际取帧时再按注册表裁图；导出时逐帧落 PNG + manifest。
CLS_ASSETS = CACHE / "cls-assets"
CLS_ASSET_INDEX = CLS_ASSETS / "catalog.json.gz"
CLS_ASSET_STATE = CLS_ASSETS / "state.json"
CLS_ASSET_FRAMES = CLS_ASSETS / "frames"
CLS_ASSET_DETAILS = CLS_ASSETS / "details"
CLS_FRAME_META = CLS_ASSETS / "frames.json"
CLS_CHAR_INLINKS = CLS_ASSETS / "char-inlinks.json.gz"
CLS_CHAR_COMPOSITES = CLS_ASSETS / "character-composites"
CLS_ASSET_VER = 4
CLS_FRAME_VER = 3                         # 3 = 人物详情补齐 Character inlink 帧
CLS_CHAR_INLINK_VER = 1
_cls_assets_ready_memo: dict = {}
_assetsjob: dict = {"running": False, "error": "", "done": 0, "total": 0,
                    "stage": ""}
_framejob: dict = {"running": False, "error": "", "done": 0, "total": 0,
                   "stage": ""}
_assetxjob: dict = {"running": False, "error": "", "done": 0, "total": 0,
                    "stage": "", "result": None}
_assets_lock = threading.Lock()
_frame_cache_lock = threading.Lock()
_assetx_lock = threading.Lock()
_cls_asset_memo: dict = {"key": None, "catalog": None}
_cls_frame_lock = threading.RLock()
_cls_detail_memo: OrderedDict = OrderedDict()
_cls_char_inlinks_memo: dict = {"key": None, "data": None, "roots": None}


def _wzjs_stamp(w: Path) -> str:
    """来源戳：json 地图包 + 全部 spritesheet 包的 名字/mtime/size。"""
    parts = []
    for pat in ("json_573635e1*", "spritesheet_*"):
        for p in sorted((w / "w").glob(pat)):
            st = p.stat()
            parts.append(f"{p.name}:{st.st_mtime:.0f}:{st.st_size}")
    parts.append(f"adapter:{_cls_adapter_stamp()}")
    return "|".join(parts)


def _wzjs_ready() -> bool:
    """大图库建好且来源包没变（客户端更新自动过期，下次导入重建）。"""
    w = _cls_w_dir()
    if w is None:
        return False
    try:
        b = json.loads(WZJS_BUILT.read_text(encoding="utf-8"))
        return (bool(b.get("ids")) and b.get("ver") == WZJS_VER
                and b.get("mver") == WZJS_MVER
                and b.get("stamp") == _wzjs_stamp(w))
    except (OSError, ValueError):
        return False


def _wzjs_mob_ids() -> list:
    """有自然刷怪（life 里 type=m）的地图 id —— 列表页「有怪/无怪」筛选用。

    正路是建库时顺手记进 built.json 的 mobs；老缓存没这个字段就扫一遍
    map.json（只看 life 有没有 type=m，文本查比重解析快一个数量级），
    结果回写 built.json，之后零成本。建库进行中不写，免得被后台任务覆盖。
    """
    try:
        b = json.loads(WZJS_BUILT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(b.get("mobs"), list):
        return b["mobs"]
    ids = []
    for mid in b.get("ids") or []:
        try:
            txt = (WZJS_MAP / mid / "map.json").read_text(encoding="utf-8")
        except OSError:
            continue
        if '"type": "m"' in txt:
            ids.append(mid)
    if not _wzjsjob["running"]:
        b["mobs"] = ids
        try:
            tmp = WZJS_BUILT.with_suffix(".tmp")
            tmp.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, WZJS_BUILT)
        except OSError:
            pass
    return ids


def _wzjs_map_lv() -> dict:
    """全库地图 → 推荐等级区间 [min,max]（图内自然刷怪怪的服务端等级聚合）。

    列表页每行徽标用；扫 1750 张 map.json 只做一次，结果回写 built.json
    （同 _wzjs_mob_ids 的缓存策略），之后零成本。建库进行中不写。
    """
    try:
        b = json.loads(WZJS_BUILT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(b.get("mob_lv"), dict):
        return b["mob_lv"]
    st = _mob_stat_table()
    if not st:
        return {}
    out: dict = {}
    for mid in b.get("ids") or []:
        try:
            mj = json.loads((WZJS_MAP / mid / "map.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        kids = {str(l.get("id", "")).lstrip("0")
                for l in mj.get("life", []) if l.get("type") == "m"}
        lvs = [st[k][0] for k in kids if k in st and (st[k][0] or 0) > 0]
        if lvs:
            out[mid] = [min(lvs), max(lvs)]
    if not _wzjsjob["running"]:
        b["mob_lv"] = out
        try:
            tmp = WZJS_BUILT.with_suffix(".tmp")
            tmp.write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, WZJS_BUILT)
        except OSError:
            pass
    return out


def _map_lv_table(life: dict[str, list[dict]]) -> dict:
    """现代库：life 反向聚合（怪→图）翻成正表 地图id → [min,max] 推荐等级。"""
    st = _mob_stat_table()
    # 客户端只有贴图，怪物等级来自服务端表；表覆盖不到的图用 info.lvLimit 兜底
    #（客户端进图/推荐范围用它，语义上是地图等级限制，不是逐怪等级）。
    info = _map_info_table()
    out: dict = {}
    for kid, rows in life.items():
        lv = (st.get(kid) or [0])[0]
        if not lv or lv <= 0:
            continue
        for r in rows:
            pair = out.setdefault(r["mapid"], [lv, lv])
            if lv < pair[0]:
                pair[0] = lv
            if lv > pair[1]:
                pair[1] = lv
    for mid, lv in info.items():
        if lv <= 0:
            continue
        pair = out.setdefault(mid, [lv, lv])
        if lv < pair[0]:
            pair[0] = lv
        if lv > pair[1]:
            pair[1] = lv
    return out


def _map_info_ready() -> bool:
    """现代地图 info 表是否已按当前 Map.nx 重建过。"""
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists():
        return False
    return (CACHE / f"mapinfo3_{int(mapnx.stat().st_mtime)}.json").exists()


def _map_info_records(log=None) -> dict:
    """现代 Map.nx 全库 info → {mapid: {name,street,lv}}（按 Map.nx mtime 缓存）。

    单次 info-all 只扫 info 节点，比 mini-all/life-all 快得多；但仍是全库遍历，
    所以放进「转换缺失数据」任务自动补齐，不要求用户手工生成数据文件。
    地图列表要和怀旧服同款显示 id + 中文名，所以这里顺便把名表一起落缓存。
    """
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists():
        return {}
    cache = CACHE / f"mapinfo3_{int(mapnx.stat().st_mtime)}.json"
    if cache.exists():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    out_csv = cache.with_suffix(".csv.tmp")
    try:
        out_csv.unlink()
    except OSError:
        pass
    if log:
        log("提取现代地图名表和等级限制（Map.nx info）…")
    _run(["nxmap", "info-all", str(out_csv)], mapnx.parent, timeout=1800)
    out: dict[str, dict] = {}
    with out_csv.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f):
            if len(row) < 4 or row[0] == "mapid":
                continue
            try:
                lv = int(row[3])
            except ValueError:
                lv = 0
            out[row[0]] = {
                "name": row[1],
                "street": row[2],
                "lv": lv,
                "link": row[4] if len(row) > 4 else "",
            }
    out_csv.unlink(missing_ok=True)
    try:
        cache.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return out


def _map_info_table(log=None) -> dict:
    """等级兜底专用视图：{mapid: lv}（数据来自 _map_info_records）。"""
    return {mid: int(rec.get("lv") or 0)
            for mid, rec in _map_info_records(log=log).items()}


def _wzjs_registry(w: Path, progress=None) -> dict:
    """加载（stamp/regver 一致时复用）或重建 spritesheet 注册表。

    inlink 前缀含 Item/Mob：掉落物图鉴、地图掉落合成都要靠它们取图标/怪物帧
    （红药水 02000000 的图标在 Item/Consume/0200 的 **inlink 表**里，主帧表没有）。
    Character 的 inlink 不注册——350 万条发型引用会把注册表撑爆，装备图标
    本来就是主帧。
    """
    stamp = _wzjs_stamp(w)
    memo_key = str(w)
    with _WZJS_REGISTRY_LOCK:
        hit = _WZJS_REGISTRY_MEMO.get(memo_key)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        with gzip.open(WZJS_REG, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        if (raw.get("stamp") == stamp and raw.get("ver") == WZJS_VER
                and raw.get("regver") == WZJS_REGVER):
            with _WZJS_REGISTRY_LOCK:
                _WZJS_REGISTRY_MEMO[memo_key] = (stamp, raw.get("reg"))
            return raw.get("reg")
    except (OSError, ValueError):
        pass
    from vendor.clssprite import build_registry
    # build_registry 期望 aa\w 子目录（bundle 都在那层）
    reg = build_registry(w / "w", progress=progress,
                         inlink_prefixes=("Map/", "Item/", "Mob/"))
    try:
        WZJS_MAP.mkdir(parents=True, exist_ok=True)
        tmp = WZJS_REG.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump({"stamp": stamp, "ver": WZJS_VER,
                       "regver": WZJS_REGVER, "reg": reg}, f, ensure_ascii=False)
        os.replace(tmp, WZJS_REG)
    except OSError:
        pass
    with _WZJS_REGISTRY_LOCK:
        _WZJS_REGISTRY_MEMO[memo_key] = (stamp, reg)
    return reg


_WZJS_REGISTRY_MEMO: dict[str, tuple[str, dict]] = {}
_WZJS_REGISTRY_LOCK = threading.Lock()


def _cls_assets_stamp(w: Path) -> str:
    """怀旧服素材目录的来源戳：json + 全部 spritesheet 包 + 适配器版本。"""
    parts = []
    for pat in ("json_*", "spritesheet_*"):
        for p in sorted((w / "w").glob(pat)):
            st = p.stat()
            parts.append(f"{p.name}:{st.st_mtime:.0f}:{st.st_size}")
    parts.append(f"adapter:{_cls_adapter_stamp()}")
    return "|".join(parts)


def _cls_asset_catalog(required: bool = True) -> dict:
    """读取怀旧服素材目录（gzip JSON，带内存 memo 与来源戳校验）。"""
    w = _cls_w_dir()
    if w is None:
        if required:
            raise CliError("找不到怀旧服数据（…\\mxdclassic\\Maplestory_Classic_Data\\"
                           "StreamingAssets\\aa）", 1)
        return {}
    stamp = _cls_assets_stamp(w)
    try:
        stat = CLS_ASSET_INDEX.stat()
        mkey = f"{stat.st_mtime_ns}:{stat.st_size}:{stamp}"
    except OSError:
        if required:
            raise CliError("怀旧服素材目录还没转换 —— 点「只转怀旧服」", 1)
        return {}
    hit = _cls_asset_memo
    if hit.get("key") == mkey and hit.get("catalog") is not None:
        return hit["catalog"]
    try:
        with gzip.open(CLS_ASSET_INDEX, "rt", encoding="utf-8") as f:
            cat = json.load(f)
        if cat.get("ver") != CLS_ASSET_VER or cat.get("stamp") != stamp:
            if required:
                raise CliError("怀旧服素材目录已过期 —— 点「只转怀旧服」重建", 1)
            return {}
    except CliError:
        raise
    except (OSError, ValueError):
        if required:
            raise CliError("怀旧服素材目录损坏 —— 点「只转怀旧服」重建", 1)
        return {}
    _cls_asset_memo.update(key=mkey, catalog=cat)
    return cat


def _cls_assets_ready() -> bool:
    w = _cls_w_dir()
    if w is None or not CLS_ASSET_INDEX.is_file() or not CLS_ASSET_STATE.is_file():
        return False
    try:
        st = json.loads(CLS_ASSET_STATE.read_text(encoding="utf-8"))
        if not (st.get("ver") == CLS_ASSET_VER
                and st.get("stamp") == _cls_assets_stamp(w)
                and bool(st.get("summary"))):
            return False
        ci = CLS_ASSET_INDEX.stat()
        key = f"{ci.st_mtime_ns}:{ci.st_size}:{st.get('stamp')}"
        memo = _cls_assets_ready_memo
        if memo.get("key") == key:
            return bool(memo.get("ok"))
        with gzip.open(CLS_ASSET_INDEX, "rt", encoding="utf-8") as f:
            cat = json.load(f)
        ok = cat.get("ver") == CLS_ASSET_VER and cat.get("stamp") == st.get("stamp")
        _cls_assets_ready_memo.update(key=key, ok=ok)
        return ok
    except (OSError, ValueError):
        return False


def _cls_assets_state() -> dict:
    w = _cls_w_dir()
    ready = _cls_assets_ready()
    summary: dict = {}
    stale = False
    if CLS_ASSET_STATE.is_file():
        try:
            state = json.loads(CLS_ASSET_STATE.read_text(encoding="utf-8"))
            summary = state.get("summary") or {}
            stale = bool(summary) and not ready
        except Exception:                  # noqa: BLE001
            summary = {}
    cats = {}
    for cat in ("character", "mob", "pet", "skill", "effect"):
        row = summary.get(cat) or {}
        cats[cat] = {"count": int(row.get("count") or 0),
                     "frames": int(row.get("frames") or 0),
                     "groups": row.get("groups") or {}}
    return {
        "dir": str(w) if w else None,
        "ready": ready,
        "stale": stale,
        "count": sum(v["count"] for v in cats.values()),
        "frames": sum(v["frames"] for v in cats.values()),
        "categories": cats,
        "building": _assetsjob["running"],
        "done": _assetsjob.get("done", 0),
        "total": _assetsjob.get("total", 0),
        "stage": _assetsjob.get("stage", ""),
        "error": _assetsjob.get("error", ""),
    }


def _cls_assets_build(log=None) -> None:
    """后台任务：建怀旧服人物/怪物/宠物/技能/特效素材目录。"""
    if not _assets_lock.acquire(blocking=False):
        return
    try:
        w = _cls_w_dir()
        if w is None:
            raise CliError("找不到怀旧服数据（…\\mxdclassic\\Maplestory_Classic_Data\\"
                           "StreamingAssets\\aa）", 1)
        _assetsjob.update(running=True, error="", done=0, total=0,
                          stage="读取 spritesheet 注册表")
        reg = _wzjs_registry(
            w, progress=lambda stage, done, total:
            _assetsjob.update(stage=stage, done=done, total=total))
        if not reg:
            raise CliError("spritesheet 注册表为空，无法生成怀旧服素材目录", 1)
        from vendor.clsassets import build_catalog
        stamp = _cls_assets_stamp(w)
        catalog = build_catalog(
            w, reg, stamp,
            progress=lambda stage, done, total:
            _assetsjob.update(stage=stage, done=done, total=total))
        CLS_ASSETS.mkdir(parents=True, exist_ok=True)
        tmp = CLS_ASSET_INDEX.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(catalog, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, CLS_ASSET_INDEX)
        state = {"ver": CLS_ASSET_VER, "stamp": stamp,
                 "summary": catalog.get("summary") or {}}
        stmp = CLS_ASSET_STATE.with_suffix(".tmp")
        stmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(stmp, CLS_ASSET_STATE)
        _cls_asset_memo.update(key=None, catalog=None)
        _cls_assets_ready_memo.update(key=None, ok=False)
        sm = catalog.get("summary") or {}
        msg = ("怀旧服素材目录完成："
               f"人物 {sm.get('character', {}).get('count', 0)} 个部件 / "
               f"{sm.get('character', {}).get('frames', 0)} 帧，"
               f"怪物 {sm.get('mob', {}).get('count', 0)} 只，"
               f"宠物 {sm.get('pet', {}).get('count', 0)} 只，"
               f"技能 {sm.get('skill', {}).get('count', 0)} 个，"
               f"特效 {sm.get('effect', {}).get('frames', 0)} 帧")
        _assetsjob["stage"] = msg
        if log:
            log(msg)
    except Exception as exc:               # noqa: BLE001
        _assetsjob["error"] = str(exc)
    finally:
        _assetsjob["running"] = False
        _assets_lock.release()


def _cls_frame_image(key: str, reg: dict | None = None):
    """按注册表键裁出一帧（PIL RGBA）；帧键只允许来自当前 spritesheet 注册表。"""
    w = _cls_w_dir()
    if w is None:
        raise CliError("找不到怀旧服数据", 1)
    if reg is None:
        reg = _wzjs_registry(w)
    entry = reg.get(key)
    if entry is None:
        raise CliError("怀旧服没有这帧资源", 2)
    with _cls_frame_lock:
        if str(w) not in _CLS_BUNDLE_TEX:
            from vendor.clsmap import BundleTex
            _CLS_BUNDLE_TEX[str(w)] = BundleTex(w)
        return _CLS_BUNDLE_TEX[str(w)].frame(entry)


def _cls_frame_cache_ready() -> bool:
    w = _cls_w_dir()
    if w is None:
        return False
    try:
        meta = json.loads(CLS_FRAME_META.read_text(encoding="utf-8"))
        return (meta.get("ver") == CLS_FRAME_VER
                and meta.get("stamp") == _cls_assets_stamp(w)
                and bool(meta.get("complete"))
                and int(meta.get("count") or 0) > 0
                and int(meta.get("done") or 0) >= int(meta.get("count") or 1))
    except (OSError, ValueError):
        return False


def _cls_frame_cache_state() -> dict:
    w = _cls_w_dir()
    meta = {}
    try:
        meta = json.loads(CLS_FRAME_META.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    building = _framejob["running"]
    return {"dir": str(w) if w else None,
            "ready": _cls_frame_cache_ready(),
            "building": building,
            "done": (_framejob.get("done", 0) if building
                     else int(meta.get("done") or _framejob.get("done", 0))),
            "total": int(meta.get("count") or _framejob.get("total", 0)),
            "stage": _framejob.get("stage", ""),
            "error": _framejob.get("error", "")}


def _cls_detail_bucket(ident: str) -> str:
    return str(ident or "")[:2] or "_"


def _cls_detail_cache_file(cat: str, group: str, ident: str) -> Path:
    """按素材 id 前缀拆卷，点开一个素材只解压这一小份详情索引。"""
    bucket = _cls_detail_bucket(ident)
    digest = hashlib.sha1(f"{cat}/{group}/{bucket}".encode("utf-8")).hexdigest()[:20]
    return CLS_ASSET_DETAILS / cat / (digest + ".json.gz")


def _cls_detail_cache_read(cat: str, group: str, ident: str, stamp: str) -> dict | None:
    p = _cls_detail_cache_file(cat, group, ident)
    try:
        st = p.stat()
        key = f"{p}:{st.st_mtime_ns}:{st.st_size}"
        data = _cls_detail_memo.get(key)
        if data is None:
            with gzip.open(p, "rt", encoding="utf-8") as f:
                data = json.load(f)
            _cls_detail_memo[key] = data
            while len(_cls_detail_memo) > 32:
                _cls_detail_memo.popitem(last=False)
        else:
            _cls_detail_memo.move_to_end(key)
        if (data.get("ver") == CLS_FRAME_VER and data.get("stamp") == stamp
                and data.get("cat") == cat and data.get("group") == group
                and data.get("bucket") == _cls_detail_bucket(ident)):
            return (data.get("items") or {}).get(str(ident))
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _cls_frame_cache_file(key: str) -> Path:
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return CLS_ASSET_FRAMES / digest[:2] / (digest + ".png")


def _cls_frame_disk_hit(key: str, digest: str | None = None) -> Path | None:
    digest = digest or hashlib.sha1(key.encode("utf-8")).hexdigest()
    p = CLS_ASSET_FRAMES / digest[:2] / (digest + ".png")
    if p.is_file():
        return p
    # 兼容旧版未分桶的一帧缓存。
    legacy = CLS_ASSET_FRAMES / (digest + ".png")
    return legacy if legacy.is_file() else None


def _cls_frame_cache_worker(args) -> dict:
    """全量帧缓存子进程：只访问一个资源注册表分片，写自己的状态文件。"""
    w = Path(str(args[0]))
    keys = list(args[1] or [])
    status_path = Path(str(args[2]))
    image_budget = int(args[3] or 256_000_000)
    total = len(keys)
    done = 0

    def status(error: str = "") -> None:
        # 父进程会轮询这个文件；Windows 下原子 rename 可能撞上读句柄，
        # 所以原地覆盖，父进程遇到半截 JSON 时当作“本次尚未更新”。
        status_path.write_text(
            json.dumps({"done": done, "total": total, "error": error}),
            encoding="utf-8")

    status()
    try:
        reg = _wzjs_registry(w)
        from vendor.clsmap import BundleTex
        tex = None
        current_bundle = ""
        for key in keys:
            entry = reg.get(key)
            if entry is None:
                raise CliError(f"注册表缺少帧：{key}", 1)
            bundle = str(entry.get("b") or "")
            if tex is None or bundle != current_bundle:
                if tex is not None:
                    tex.clear_cache()
                    gc.collect()
                tex = BundleTex(w)
                tex.MAX_BYTES = image_budget
                current_bundle = bundle
            digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
            if _cls_frame_disk_hit(key, digest) is None:
                im = tex.frame(entry)
                if im is None:
                    raise CliError(f"这帧贴图读取失败：{key}", 1)
                p = CLS_ASSET_FRAMES / digest[:2] / (digest + ".png")
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_suffix(f".{os.getpid()}.tmp")
                im.save(tmp, format="PNG", compress_level=1)
                os.replace(tmp, p)
            done += 1
            if done % 100 == 0 or done == total:
                status()
        if tex is not None:
            tex.clear_cache()
        status()
        return {"done": done, "total": total, "error": ""}
    except Exception as exc:                       # noqa: BLE001
        status(str(exc))
        raise


def _cls_reset_bundle_cache(w: Path) -> None:
    with _cls_frame_lock:
        tex = _CLS_BUNDLE_TEX.pop(str(w), None)
    if tex is not None and hasattr(tex, "clear_cache"):
        tex.clear_cache()
        gc.collect()


_CLS_CHAR_INLINK_PARTS = {
    "Face", "Cap", "Coat", "Pants", "Longcoat", "Shoes", "Glove",
    "Cape", "Shield", "Weapon",
}


def _cls_char_inlink_roots(catalog: dict) -> set[str]:
    roots: set[str] = set()
    for items in (((catalog.get("assets") or {}).get("character") or {}).values()):
        for ent in items.values():
            if ent.get("root"):
                roots.add(str(ent["root"]))
            roots.update(str(r) for r in (ent.get("extra_roots") or []) if r)
    return roots


def _cls_char_inlinks_load(stamp: str, catalog: dict) -> tuple[dict, dict]:
    """读取 Character inlink 索引（仅非头发部位），并按素材根缓存切片。"""
    try:
        st = CLS_CHAR_INLINKS.stat()
        key = f"{st.st_mtime_ns}:{st.st_size}:{stamp}"
        if _cls_char_inlinks_memo.get("key") == key:
            return (_cls_char_inlinks_memo.get("data") or {},
                    _cls_char_inlinks_memo.get("roots") or {})
        with gzip.open(CLS_CHAR_INLINKS, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        if raw.get("ver") != CLS_CHAR_INLINK_VER or raw.get("stamp") != stamp:
            return {}, {}
        data = raw.get("inlinks") or {}
        from vendor.clsassets import build_root_index
        roots = build_root_index(data, _cls_char_inlink_roots(catalog))
        _cls_char_inlinks_memo.update(key=key, data=data, roots=roots)
        return data, roots
    except (OSError, ValueError, AttributeError):
        return {}, {}


def _cls_char_inlinks_build(w: Path, stamp: str, log=None) -> dict:
    """扫描 spritesheet 描述符，收集人物服装/武器 inlink。

    发型有 400 多万条动作引用，但对整套人物合成没有新增像素；这里跳过
    发型，只保留肤色、脸、衣服、鞋、手套、披风、武器等约 50 万条。
    """
    try:
        with gzip.open(CLS_CHAR_INLINKS, "rt", encoding="utf-8") as f:
            old = json.load(f)
        if old.get("ver") == CLS_CHAR_INLINK_VER and old.get("stamp") == stamp:
            return old.get("inlinks") or {}
    except (OSError, ValueError):
        pass

    def wanted(wzpath: str, _sub: str, _v: int, px, py) -> bool:
        parts = str(wzpath or "").split("/")
        if len(parts) < 2 or parts[0] != "Character":
            return False
        slot = parts[1]
        return slot in _CLS_CHAR_INLINK_PARTS or slot.isdigit()

    if log:
        log("扫描怀旧服人物 spritesheet（补齐衣服/武器 inlink 帧）…")
    _framejob["stage"] = "扫描人物 inlink 索引"
    from vendor.clssprite import build_registry
    out: dict = {}
    build_registry(
        w / "w",
        progress=lambda stage, done, total: _framejob.update(
            stage=f"扫描人物 inlink 索引：{stage}", done=done, total=total),
        inlink_prefixes=("Character/",), main_sink=None,
        inlink_sink=out, inlink_filter=wanted)
    CLS_ASSETS.mkdir(parents=True, exist_ok=True)
    tmp = CLS_CHAR_INLINKS.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump({"ver": CLS_CHAR_INLINK_VER, "stamp": stamp,
                   "inlinks": out}, f, ensure_ascii=False,
                  separators=(",", ":"))
    os.replace(tmp, CLS_CHAR_INLINKS)
    _cls_char_inlinks_memo.update(key=None, data=None, roots=None)
    if log:
        log(f"人物 inlink 索引完成：{len(out)} 帧")
    return out


def _cls_frame_cache_build(log=None) -> None:
    """转换阶段把全部可浏览帧裁成 PNG，并生成按分类卷读取的详情索引。"""
    if not _frame_cache_lock.acquire(blocking=False):
        return
    try:
        w = _cls_w_dir()
        if w is None:
            raise CliError("找不到怀旧服数据", 1)
        catalog = _cls_asset_catalog()
        stamp = str(catalog.get("stamp") or _cls_assets_stamp(w))
        old_meta = {}
        try:
            old_meta = json.loads(CLS_FRAME_META.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if old_meta.get("stamp") != stamp:
            # 客户端资源更新后，旧 PNG 与详情索引都不能再复用。
            if CLS_ASSET_FRAMES.exists():
                drop_dir(CLS_ASSET_FRAMES)
            if CLS_ASSET_DETAILS.exists():
                drop_dir(CLS_ASSET_DETAILS)
            _cls_detail_memo.clear()
        _framejob.update(running=True, error="", done=0, total=0,
                         stage="补齐怀旧服人物 inlink 帧")
        char_inlinks = _cls_char_inlinks_build(w, stamp, log=log)
        if (old_meta.get("ver") != CLS_FRAME_VER
                and CLS_ASSET_DETAILS.exists()):
            # 详情索引格式升级只换小卷，已落盘的逐帧 PNG 保持复用。
            drop_dir(CLS_ASSET_DETAILS)
            _cls_detail_memo.clear()
        reg = _wzjs_registry(w)
        from vendor.clsassets import (asset_detail, build_root_index,
                                      classify_key)
        assets = catalog.get("assets") or {}
        roots = {str(ent.get("root") or "")
                 for groups in assets.values()
                 for items in groups.values()
                 for ent in items.values()}
        roots.update(str(r) for groups in assets.values()
                     for items in groups.values()
                     for ent in items.values()
                     for r in (ent.get("extra_roots") or []))
        root_index = build_root_index(reg, roots)
        char_inlink_index = build_root_index(
            char_inlinks, _cls_char_inlink_roots(catalog))

        needed: set[str] = set()
        assets_written = 0
        for cat, groups in assets.items():
            for group, items in groups.items():
                buckets: dict[str, dict[str, dict]] = {}
                for ident in items:
                    d = asset_detail(
                        reg, catalog, cat, group, ident,
                        root_index=root_index,
                        inlink_reg=char_inlinks if cat == "character" else None,
                        inlink_root_index=char_inlink_index if cat == "character" else None)
                    buckets.setdefault(_cls_detail_bucket(str(ident)), {})[str(ident)] = d
                    assets_written += 1
                    if d.get("frames"):
                        needed.update(str(fr.get("key")) for fr in d["frames"]
                                      if fr.get("key"))
                    for seq in d.get("seqs") or []:
                        needed.update(str(fr.get("key"))
                                      for fr in seq.get("frames") or []
                                      if fr.get("key"))
                    needed.update(str(fr.get("key")) for fr in d.get("icons") or []
                                  if fr.get("key"))
                for bucket_name, bucket_items in buckets.items():
                    payload = {"ver": CLS_FRAME_VER, "stamp": stamp,
                               "cat": cat, "group": group,
                               "bucket": bucket_name, "items": bucket_items}
                    dst = _cls_detail_cache_file(cat, group, bucket_name)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_suffix(f".{os.getpid()}.tmp")
                    with gzip.open(tmp, "wt", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False,
                                  separators=(",", ":"))
                    os.replace(tmp, dst)
                _framejob["stage"] = (
                    f"整理素材详情索引 {assets_written} 个（{cat}/{group}）")

        # 按底层 atlas 排序，连续裁剪同一张图上的帧，避免反复解包和解码。
        ordered = sorted(
            (k for k in needed if k in reg),
            key=lambda k: (str(reg[k].get("b") or ""),
                           int(reg[k].get("p") or 0), k))
        total = len(ordered)
        _framejob.update(total=total, stage=f"生成素材帧缓存 0/{total}")
        CLS_ASSETS.mkdir(parents=True, exist_ok=True)

        def write_meta(done: int, complete: bool) -> None:
            meta = {"ver": CLS_FRAME_VER, "stamp": stamp, "count": total,
                    "done": done, "assets": len(needed), "complete": complete}
            tmp = CLS_FRAME_META.with_suffix(".tmp")
            tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            for attempt in range(20):
                try:
                    os.replace(tmp, CLS_FRAME_META)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)

        write_meta(0, total == 0)
        done = 0
        if total:
            # 同一 atlas 尽量留在同一分片；再按帧数贪心分配，避免某个进程
            # 分到几个超大图集后成为尾拖。
            groups: list[list[str]] = []
            last_sig = None
            for key in ordered:
                entry = reg[key]
                sig = (str(entry.get("b") or ""), int(entry.get("p") or 0))
                if sig != last_sig:
                    groups.append([])
                    last_sig = sig
                groups[-1].append(key)

            workers = min(4, len(groups), max(1, total // 2000),
                          max(1, os.cpu_count() or 1))
            shards: list[list[str]] = [[] for _ in range(workers)]
            loads = [0] * workers
            for group in groups:
                idx = min(range(workers), key=loads.__getitem__)
                shards[idx].extend(group)
                loads[idx] += len(group)

            workdir = CLS_ASSETS / "frame-work"
            if workdir.exists():
                drop_dir(workdir)
            workdir.mkdir(parents=True, exist_ok=True)
            jobs = []
            statuses = []
            for i, keys in enumerate(shards):
                shard_path = workdir / f"shard-{i}.json"
                status_path = workdir / f"status-{i}.json"
                shard_path.write_text(json.dumps(keys, ensure_ascii=False),
                                      encoding="utf-8")
                jobs.append((str(w), keys, str(status_path), 256_000_000))
                statuses.append(status_path)

            # 父进程只保留帧键；资源包对象交给每个子进程各自持有，避免
            # 同时把数 GB 的已解包大图留在 Web 服务进程里。
            try:
                with _WZJS_REGISTRY_LOCK:
                    _WZJS_REGISTRY_MEMO.pop(str(w), None)
                root_index.clear()
                del root_index
                del reg
                gc.collect()
            except NameError:
                pass

            ex = ProcessPoolExecutor(max_workers=workers)
            try:
                pending = {ex.submit(_cls_frame_cache_worker, job) for job in jobs}
                last_meta = 0
                while pending:
                    finished, pending = wait(
                        pending, timeout=0.5, return_when=FIRST_COMPLETED)
                    shard_done = 0
                    for sp in statuses:
                        try:
                            shard_done += int(json.loads(
                                sp.read_text(encoding="utf-8")).get("done") or 0)
                        except (OSError, ValueError):
                            pass
                    done = min(total, max(done, shard_done))
                    _framejob["done"] = done
                    _framejob["stage"] = (
                        f"并行生成素材帧缓存 {done}/{total}（{workers} 路）")
                    if done - last_meta >= 1000:
                        write_meta(done, False)
                        last_meta = done
                    for fut in finished:
                        fut.result()
            finally:
                ex.shutdown(wait=True, cancel_futures=True)
            for p in workdir.glob("*"):
                try:
                    p.unlink()
                except OSError:
                    pass
            try:
                workdir.rmdir()
            except OSError:
                pass
        write_meta(done, True)
        _framejob["stage"] = f"素材帧缓存完成：{done} 帧"
        if log:
            log(f"怀旧服素材帧缓存完成：{done} 帧 / {assets_written} 个素材")
    except Exception as exc:                       # noqa: BLE001
        _framejob["error"] = str(exc)
    finally:
        _framejob["running"] = False
        _frame_cache_lock.release()


def c_cls_frame_png(key: str, reg: dict | None = None) -> Path:
    key = str(key or "")
    if not key:
        raise CliError("k 必填", 2)
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    hit = _cls_frame_disk_hit(key, digest)
    if hit is not None:
        return hit
    w = _cls_w_dir()
    if reg is None:
        reg = _wzjs_registry(w)
    if key not in reg:
        raise CliError("怀旧服没有这帧资源", 2)
    p = CLS_ASSET_FRAMES / digest[:2] / (digest + ".png")
    p.parent.mkdir(parents=True, exist_ok=True)
    im = _cls_frame_image(key, reg=reg)
    if im is None:
        raise CliError("这帧贴图读取失败", 1)
    with _cls_frame_lock:
        if not p.is_file():
            tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            # 像素画用低压缩级别，换取全库 55 万帧预热时的吞吐。
            im.save(tmp, format="PNG", compress_level=1)
            os.replace(tmp, p)
    return p


_CLS_CAT_ALIASES = {"char": "character", "chars": "character",
                    "monster": "mob", "mobs": "mob", "pets": "pet",
                    "skills": "skill", "effects": "effect"}


def _cls_cat(cat: str) -> str:
    cat = str(cat or "").strip().lower()
    cat = _CLS_CAT_ALIASES.get(cat, cat)
    if cat not in ("character", "mob", "pet", "skill", "effect"):
        raise CliError("未知怀旧服素材类别（可用 character/mob/pet/skill/effect）", 2)
    return cat


def c_cls_assets(cat: str = "mob", group: str = "", q: str = "") -> dict:
    """怀旧服素材目录列表；技能不带 group 时同时返回职业卷列表。"""
    cat = _cls_cat(cat)
    catalog = _cls_asset_catalog()
    from vendor.clsassets import list_rows
    d = list_rows(catalog, cat, group, q)
    items = d.get("items") or []
    out = {"cat": cat, "group": group, "count": d.get("count", 0),
           "groups": d.get("groups") or [], "items": items,
           "rows": items}
    if cat == "mob":
        for row in items:
            row.update(raw=row["id"], tier="normal", level=0, hp=0, exp=0,
                       img_ok=bool(row.get("icon_url")))
    elif cat == "pet":
        for row in items:
            row["icon"] = row.get("icon_url") or ""
    elif cat == "character" and not group:
        sm = (catalog.get("summary") or {}).get("character", {})
        out["groups"] = [{"id": k, "count": int(v.get("count") or 0),
                           "frames": int(v.get("frames") or 0)}
                          for k, v in sorted((sm.get("groups") or {}).items())]
    elif cat == "skill" and not group:
        sm = (catalog.get("summary") or {}).get("skill", {})
        jobs = [{"id": k, "skills": int(v.get("count") or 0),
                 "frames": int(v.get("frames") or 0)}
                for k, v in sorted((sm.get("groups") or {}).items(),
                                   key=lambda kv: ((0, int(kv[0]))
                                                   if kv[0].isdigit()
                                                   else (1, kv[0])))]
        out["jobs"] = jobs
        out["items"] = []
        out["rows"] = []
    return out


def c_cls_asset_detail(cat: str, group: str, ident: str) -> dict:
    """怀旧服单个素材的动作 / 逐帧元数据。"""
    cat = _cls_cat(cat)
    catalog = _cls_asset_catalog()
    if not group:
        groups = ((catalog.get("assets") or {}).get(cat) or {})
        for gname, items in groups.items():
            if ident in items:
                group = gname
                break
    stamp = str(catalog.get("stamp") or "")
    d = _cls_detail_cache_read(cat, group, str(ident), stamp)
    if d is None:
        w = _cls_w_dir()
        if w is None:
            raise CliError("找不到怀旧服数据", 1)
        reg = _wzjs_registry(w)
        from vendor.clsassets import asset_detail
        try:
            inlinks, inlink_index = ({}, {})
            if cat == "character":
                inlinks, inlink_index = _cls_char_inlinks_load(stamp, catalog)
            d = asset_detail(reg, catalog, cat, group, str(ident),
                             inlink_reg=inlinks if cat == "character" else None,
                             inlink_root_index=inlink_index if cat == "character" else None)
        except KeyError:
            raise CliError(f"怀旧服没有这个素材：{cat}/{group}/{ident}", 1)
    return _cls_asset_detail_payload(cat, group, ident, d)


def _cls_asset_detail_payload(cat: str, group: str, ident: str, d: dict) -> dict:
    if cat in ("mob", "pet", "character"):
        return {
            **d,
            "dir": f"怀旧服资源包直接读取 · {d.get('root', '')}",
            "frames": d.get("frames") or [],
            "src": "classic",
        }
    seqs = []
    for seq in d.get("seqs") or []:
        q = dict(seq)
        q.update(_skill_seq_layer(str(q.get("name") or "")))
        q["frames"] = [{**fr, "img": fr.get("file") or (fr.get("rel") or "") + ".png"}
                       for fr in q.get("frames") or []]
        seqs.append(q)
    icons = []
    for ic in d.get("icons") or []:
        icons.append(ic.get("url") or "")
    manifest = {"job": group, "id": d.get("id") or str(ident),
                "name": d.get("name") or "", "seqs": seqs, "icons": icons}
    return {"job": group, "id": d.get("id") or str(ident),
            "name": d.get("name") or "",
            "dir": f"怀旧服资源包直接读取 · {d.get('root', '')}",
            "count": d.get("count") or 0, "manifest": manifest,
            "icons": icons, "src": "classic"}


_CLS_CHAR_GROUPS = ("skin", "hair", "face", "cap", "coat", "pants",
                    "longcoat", "shoes", "glove", "cape", "shield", "weapon")
_CLS_CHAR_ACTIONS = ("stand1", "stand2", "walk1", "walk2", "swingO1",
                     "swingO2", "swingO3", "swingOF", "jump", "alert")

# 怀旧服人物各动作的参考锚点（与原客户端一致，取自同版本 Character WZ 的
# body/head map：navel / neck / armHand / handMove / headNeck / headBrow）。
# 没有这张表时，头发、衣服、鞋、武器都会被错放到身体原点下方。
_CLS_CHAR_ANCHORS = {
    "stand1": {
        0: {"navel": (-8, -21), "neck": (-4, -32), "armHand": (4, -15), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-7, -20), "neck": (-4, -32), "armHand": (5, -15), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-6, -21), "neck": (-4, -32), "armHand": (6, -15), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "stand2": {
        0: {"navel": (-8, -21), "neck": (-4, -32), "armHand": (-3, -21), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-7, -20), "neck": (-4, -32), "armHand": (-2, -21), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-6, -21), "neck": (-4, -32), "armHand": (-1, -21), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "walk1": {
        0: {"navel": (-6, -20), "neck": (-4, -32), "armHand": (7, -17), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-6, -20), "neck": (-4, -31), "armHand": (-2, -14), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-6, -20), "neck": (-4, -32), "armHand": (7, -16), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        3: {"navel": (-6, -18), "neck": (-4, -31), "armHand": (10, -17), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "walk2": {
        0: {"navel": (-6, -20), "neck": (-4, -32), "armHand": (-2, -21), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-6, -20), "neck": (-4, -31), "armHand": (-3, -20), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-6, -20), "neck": (-4, -32), "armHand": (-2, -21), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        3: {"navel": (-6, -18), "neck": (-4, -31), "armHand": (-1, -18), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "swingO1": {
        0: {"navel": (-1, -16), "neck": (-9, -26), "armHand": (-6, -16), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-8, -20), "neck": (-10, -31), "armHand": (-16, -19), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-29, -17), "neck": (-37, -25), "armHand": (-10, -36), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "swingO2": {
        0: {"navel": (-6, -20), "neck": (-4, -32), "armHand": (-23, -36), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-8, -18), "neck": (-13, -30), "armHand": (-29, -19), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-11, -16), "neck": (-17, -27), "armHand": (8, -15), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "swingO3": {
        0: {"navel": (-8, -16), "neck": (-11, -27), "armHand": (12, -29), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-24, -17), "neck": (-31, -28), "armHand": (-44, -20), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-30, -16), "neck": (-34, -26), "armHand": (-37, -17), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "swingOF": {
        0: {"navel": (-7, -17), "neck": (-14, -26), "armHand": (-7, -17), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-13, -31), "neck": (-9, -42), "armHand": (-13, -31), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-27, -25), "neck": (-29, -38), "armHand": (-27, -25), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
        3: {"navel": (-39, -12), "neck": (-52, -21), "armHand": (-19, -25), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "jump": {
        0: {"navel": (-5, -18), "neck": (-4, -30), "armHand": (-1, -26), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
    "alert": {
        0: {"navel": (-3, -18), "neck": (-4, -29), "armHand": (3, -14), "handMove": (-11, -20), "headNeck": (0, 15), "headBrow": (-4, -5)},
        1: {"navel": (-3, -19), "neck": (-4, -30), "armHand": (2, -14), "handMove": (-13, -19), "headNeck": (0, 15), "headBrow": (-4, -5)},
        2: {"navel": (-3, -20), "neck": (-4, -31), "armHand": (3, -14), "handMove": (-15, -17), "headNeck": (0, 15), "headBrow": (-4, -5)},
    },
}
_CLS_CHAR_DEFAULT_ANCHOR = {"navel": (-8, -21), "neck": (-4, -32), "armHand": (4, -15), "handMove": (0, 0), "headNeck": (0, 15), "headBrow": (-4, -5)}
# 各部位自身 map 锚点（相对该部位画布原点）；衣身/袖子/裤/鞋/手套/披风各不相同。
_CLS_CHAR_NAVEL_MAP = {
    "mail": (-5, 0), "mailArm": (-11, 6), "pants": (-6, -7),
    "shoes": (-3, -21), "lGlove": (5, -4), "rGlove": (-19, -11),
    "cape": (-6, 3), "backpack": (-6, 3),
}
_CLS_CHAR_ARM_NAVEL = {
    ("stand1", 0): (-13, -1), ("stand1", 1): (-13, 0), ("stand1", 2): (-13, -1),
    ("stand2", 0): (-11, 1), ("stand2", 1): (-11, 2), ("stand2", 2): (-10, 1),
    ("walk1", 0): (-12, 2), ("walk1", 1): (-6, -1), ("walk1", 2): (-12, 2), ("walk1", 3): (-13, 4),
    ("walk2", 0): (-6, 3), ("walk2", 1): (-5, 2), ("walk2", 2): (-6, 3), ("walk2", 3): (-6, 4),
    ("swingO1", 0): (5, 2), ("swingO1", 1): (5, 4), ("swingO1", 2): (-8, 18),
    ("swingO2", 0): (11, 12), ("swingO2", 1): (13, 9), ("swingO2", 2): (-14, 3),
    ("swingO3", 0): (-14, 10), ("swingO3", 1): (11, 5), ("swingO3", 2): (-2, 1),
    ("swingOF", 3): (8, -1),
    ("jump", 0): (-7, 5),
    ("alert", 0): (-11, 1), ("alert", 1): (-11, 1), ("alert", 2): (-11, -1),
}
# 每个动作/帧、每个逻辑层在人物坐标系里的左上角基准（已经合并 navel/neck/brow/
# hand 等锚点）。实际绘制位置 = 该基准 - (该帧自身的 ox, oy)。
_CLS_CHAR_LAYER_POS = {
    "stand1": {
        0: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (4, -15), "shield": (4, -15), "arm": (5, -20), "mail": (-3, -21), "mailArm": (3, -27), "pants": (-2, -14), "shoes": (-5, 0), "lGlove": (-13, -17), "rGlove": (11, -10), "cape": (-2, -24)},
        1: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (5, -15), "shield": (5, -15), "arm": (6, -20), "mail": (-5, -21), "mailArm": (4, -27), "pants": (-2, -14), "shoes": (-5, 0), "lGlove": (-14, -15), "rGlove": (11, -10), "cape": (-2, -24)},
        2: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (6, -15), "shield": (6, -15), "arm": (7, -20), "mail": (-5, -21), "mailArm": (5, -27), "pants": (-2, -14), "shoes": (-5, 0), "lGlove": (-14, -15), "rGlove": (12, -10), "cape": (-2, -24)},
    },
    "stand2": {
        0: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (-3, -21), "shield": (-3, -21), "arm": (3, -22), "mail": (-3, -21), "mailArm": (1, -26), "pants": (-2, -14), "shoes": (-5, 0), "lGlove": (-15, -14), "rGlove": (3, -17), "cape": (-2, -24)},
        1: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (-2, -21), "shield": (-2, -21), "arm": (4, -22), "mail": (-5, -21), "mailArm": (2, -26), "pants": (-2, -14), "shoes": (-5, 0), "lGlove": (-14, -14), "rGlove": (4, -17), "cape": (-2, -24)},
        2: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (-1, -21), "shield": (-1, -21), "arm": (4, -22), "mail": (-5, -21), "mailArm": (3, -27), "pants": (-2, -14), "shoes": (-5, 0), "lGlove": (-13, -15), "rGlove": (5, -17), "cape": (-2, -24)},
    },
    "walk1": {
        0: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (7, -17), "shield": (7, -17), "arm": (6, -22), "mail": (-3, -22), "mailArm": (4, -28), "pants": (-1, -13), "shoes": (3, -6), "lGlove": (-15, -20), "rGlove": (14, -13), "cape": (0, -24)},
        1: {"body": (0, 0), "head": (-4, -46), "hair": (-8, -51), "face": (-7, -39), "weapon": (-2, -14), "shield": (-2, -14), "arm": (0, -19), "mail": (-2, -21), "mailArm": (3, -25), "pants": (-4, -12), "shoes": (-3, -5), "lGlove": (-11, -16), "rGlove": (5, -11), "cape": (1, -23)},
        2: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (7, -16), "shield": (7, -16), "arm": (6, -22), "mail": (-3, -22), "mailArm": (4, -28), "pants": (-2, -13), "shoes": (-2, -3), "lGlove": (-16, -18), "rGlove": (14, -13), "cape": (1, -24)},
        3: {"body": (0, 0), "head": (-4, -46), "hair": (-8, -51), "face": (-7, -39), "weapon": (10, -17), "shield": (10, -17), "arm": (7, -22), "mail": (-5, -21), "mailArm": (4, -30), "pants": (-2, -13), "shoes": (-4, -6), "lGlove": (-17, -25), "rGlove": (16, -13), "cape": (2, -23)},
    },
    "walk2": {
        0: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (-2, -21), "shield": (-2, -21), "arm": (0, -23), "mail": (-3, -22), "mailArm": (3, -26), "pants": (-1, -13), "shoes": (3, -6), "lGlove": (-13, -14), "rGlove": (5, -17), "cape": (0, -24)},
        1: {"body": (0, 0), "head": (-4, -46), "hair": (-8, -51), "face": (-7, -39), "weapon": (-3, -20), "shield": (-3, -20), "arm": (-1, -22), "mail": (-2, -21), "mailArm": (2, -25), "pants": (-4, -12), "shoes": (-3, -5), "lGlove": (-14, -13), "rGlove": (4, -16), "cape": (1, -23)},
        2: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (-2, -21), "shield": (-2, -21), "arm": (0, -23), "mail": (-3, -22), "mailArm": (3, -26), "pants": (-2, -13), "shoes": (-2, -3), "lGlove": (-13, -14), "rGlove": (5, -17), "cape": (1, -24)},
        3: {"body": (0, 0), "head": (-4, -46), "hair": (-8, -51), "face": (-7, -39), "weapon": (-1, -18), "shield": (-1, -18), "arm": (0, -22), "mail": (-3, -21), "mailArm": (4, -26), "pants": (-2, -13), "shoes": (-4, -6), "lGlove": (-12, -14), "rGlove": (6, -16), "cape": (2, -23)},
    },
    "swingO1": {
        0: {"body": (0, 0), "head": (-9, -41), "hair": (-13, -46), "face": (-12, -34), "weapon": (-6, -16), "shield": (-6, -16), "arm": (-6, -18), "mail": (1, -19), "mailArm": (-10, -20), "pants": (1, -14), "shoes": (0, -4), "cape": (3, -21)},
        1: {"body": (0, 0), "head": (-10, -46), "hair": (-14, -51), "face": (-13, -39), "weapon": (-16, -19), "shield": (-16, -19), "arm": (-13, -24), "mail": (-2, -22), "mailArm": (-15, -28), "pants": (-2, -17), "shoes": (3, -3), "lGlove": (4, -20), "rGlove": (-10, -15), "cape": (0, -24)},
        2: {"body": (0, 0), "head": (-37, -40), "hair": (-41, -45), "face": (-40, -33), "weapon": (-10, -36), "shield": (-10, -36), "arm": (-21, -35), "mail": (-26, -18), "mailArm": (-25, -31), "pants": (-27, -15), "shoes": (-23, -1), "lGlove": (-35, -20), "rGlove": (-6, -33), "cape": (-23, -21)},
    },
    "swingO2": {
        0: {"body": (0, 0), "head": (-4, -47), "hair": (-8, -52), "face": (-7, -40), "weapon": (-23, -36), "shield": (-23, -36), "arm": (-17, -32), "mail": (-3, -21), "mailArm": (-17, -28), "pants": (-2, -15), "shoes": (-6, 0), "lGlove": (-14, -19), "rGlove": (-18, -29), "cape": (3, -24)},
        1: {"body": (0, 0), "head": (-13, -45), "hair": (-17, -50), "face": (-16, -38), "weapon": (-29, -19), "shield": (-29, -19), "arm": (-21, -27), "mail": (-8, -20), "mailArm": (-22, -24), "pants": (-6, -16), "shoes": (-10, -1), "rGlove": (-23, -23), "cape": (-1, -23)},
        2: {"body": (0, 0), "head": (-17, -42), "hair": (-21, -47), "face": (-20, -35), "weapon": (8, -15), "shield": (8, -15), "arm": (3, -19), "mail": (-12, -19), "mailArm": (-6, -23), "pants": (-9, -14), "shoes": (-9, 0), "lGlove": (-27, -24), "rGlove": (13, -11), "cape": (-10, -20)},
    },
    "swingO3": {
        0: {"body": (0, 0), "head": (-11, -42), "hair": (-15, -47), "face": (-14, -35), "weapon": (12, -29), "shield": (12, -29), "arm": (6, -26), "mail": (-16, -17), "mailArm": (-3, -24), "pants": (-4, -14), "shoes": (-5, -1), "lGlove": (-32, -21), "rGlove": (16, -23), "cape": (-3, -20)},
        1: {"body": (0, 0), "head": (-31, -43), "hair": (-35, -48), "face": (-34, -36), "weapon": (-44, -20), "shield": (-44, -20), "arm": (-35, -22), "mail": (-18, -20), "mailArm": (-35, -24), "pants": (-17, -16), "shoes": (-15, -3), "rGlove": (-37, -15), "cape": (-17, -22)},
        2: {"body": (0, 0), "head": (-34, -41), "hair": (-38, -46), "face": (-37, -34), "weapon": (-37, -17), "shield": (-37, -17), "arm": (-28, -17), "mail": (-24, -19), "mailArm": (-35, -20), "pants": (-24, -14), "shoes": (-22, -4), "cape": (-22, -21)},
    },
    "swingOF": {
        0: {"body": (0, 0), "head": (-14, -41), "hair": (-18, -46), "face": (-17, -34), "weapon": (-7, -17), "shield": (-7, -17), "mail": (-10, -22), "pants": (-9, -13), "shoes": (-10, 0), "lGlove": (-12, -8), "rGlove": (17, -19), "cape": (-20, -22)},
        1: {"body": (0, 0), "head": (-9, -57), "hair": (-13, -62), "face": (-12, -50), "weapon": (-13, -31), "shield": (-13, -31), "mail": (-16, -37), "mailAcc": (-9, -25), "pants": (-11, -28), "shoes": (-11, -13), "cape": (-31, -35)},
        2: {"body": (0, 0), "head": (-29, -53), "hair": (-33, -58), "face": (-32, -46), "weapon": (-27, -25), "shield": (-27, -25), "mail": (-33, -29), "pants": (-21, -26), "shoes": (-7, -17), "cape": (-21, -30)},
        3: {"body": (0, 0), "head": (-52, -36), "hair": (-56, -41), "face": (-55, -29), "weapon": (-19, -25), "shield": (-19, -25), "arm": (-47, -11), "mail": (-44, -20), "mailArm": (-51, -16), "pants": (-43, -13), "shoes": (-41, -3), "lGlove": (-54, -2), "rGlove": (-16, -22), "cape": (-39, -17)},
    },
    "jump": {
        0: {"body": (0, 0), "head": (-4, -45), "hair": (-8, -50), "face": (-7, -38), "weapon": (-1, -26), "shield": (-1, -26), "arm": (2, -23), "mail": (-5, -20), "mailArm": (6, -26), "pants": (-5, -15), "shoes": (-5, -7), "lGlove": (-12, -21), "rGlove": (5, -20), "cape": (0, -22)},
    },
    "alert": {
        0: {"body": (0, 0), "head": (-4, -44), "hair": (-8, -49), "face": (-7, -37), "weapon": (3, -14), "shield": (3, -14), "arm": (8, -19), "mail": (-4, -19), "mailArm": (6, -26), "pants": (-2, -12), "shoes": (-4, 0), "rGlove": (8, -11), "cape": (-2, -21)},
        1: {"body": (0, 0), "head": (-4, -45), "hair": (-8, -50), "face": (-7, -38), "weapon": (2, -14), "shield": (2, -14), "arm": (8, -20), "mail": (-4, -20), "mailArm": (5, -25), "pants": (-2, -12), "shoes": (-4, 0), "rGlove": (8, -10), "cape": (-2, -22)},
        2: {"body": (0, 0), "head": (-4, -46), "hair": (-8, -51), "face": (-7, -39), "weapon": (3, -14), "shield": (3, -14), "arm": (8, -19), "mail": (-3, -22), "mailArm": (5, -26), "pants": (-2, -13), "shoes": (-4, 0), "rGlove": (8, -9), "cape": (-2, -23)},
    },
}
# 服装/鞋/手套/披风的最终左上角位置（坐标已经抵消各素材自身的 origin；
# 这样不同鞋子/衣服即使 origin 不同，脚底/肩线仍然对齐）。
_CLS_CHAR_DRAW_POS = {
    "stand1": {
        0: {"mail": (-14, -30), "mailArm": (0, -31), "pants": (-11, -20), "shoes": (-15, -5), "lGlove": (-16, -21), "rGlove": (0, -19), "cape": (-13, -33)},
        1: {"mail": (-15, -30), "mailArm": (1, -31), "pants": (-11, -20), "shoes": (-15, -5), "lGlove": (-17, -19), "rGlove": (1, -19), "cape": (-13, -33)},
        2: {"mail": (-15, -30), "mailArm": (1, -31), "pants": (-11, -20), "shoes": (-15, -5), "lGlove": (-18, -19), "rGlove": (2, -19), "cape": (-13, -33)},
    },
    "stand2": {
        0: {"mail": (-14, -30), "mailArm": (-2, -31), "pants": (-11, -20), "shoes": (-15, -5), "lGlove": (-18, -19), "rGlove": (-8, -26), "cape": (-13, -33)},
        1: {"mail": (-15, -30), "mailArm": (-1, -31), "pants": (-11, -20), "shoes": (-15, -5), "lGlove": (-17, -19), "rGlove": (-7, -26), "cape": (-13, -33)},
        2: {"mail": (-15, -30), "mailArm": (0, -31), "pants": (-11, -20), "shoes": (-15, -5), "lGlove": (-16, -19), "rGlove": (-6, -26), "cape": (-13, -33)},
    },
    "walk1": {
        0: {"mail": (-14, -31), "mailArm": (0, -31), "pants": (-10, -20), "shoes": (-2, -11), "lGlove": (-19, -23), "rGlove": (3, -22), "cape": (-11, -33)},
        1: {"mail": (-13, -30), "mailArm": (0, -30), "pants": (-13, -18), "shoes": (-16, -10), "lGlove": (-14, -21), "rGlove": (-6, -20), "cape": (-10, -32)},
        2: {"mail": (-14, -31), "mailArm": (0, -31), "pants": (-11, -20), "shoes": (-8, -8), "lGlove": (-19, -23), "rGlove": (3, -22), "cape": (-10, -33)},
        3: {"mail": (-16, -30), "mailArm": (0, -32), "pants": (-11, -19), "shoes": (-15, -11), "lGlove": (-21, -27), "rGlove": (5, -22), "cape": (-9, -32)},
    },
    "walk2": {
        0: {"mail": (-14, -31), "mailArm": (0, -31), "pants": (-10, -20), "shoes": (-2, -11), "lGlove": (-16, -19), "rGlove": (-6, -26), "cape": (-11, -33)},
        1: {"mail": (-13, -30), "mailArm": (-1, -30), "pants": (-13, -18), "shoes": (-16, -10), "lGlove": (-17, -18), "rGlove": (-7, -25), "cape": (-10, -32)},
        2: {"mail": (-14, -31), "mailArm": (0, -31), "pants": (-11, -20), "shoes": (-8, -8), "lGlove": (-16, -19), "rGlove": (-6, -26), "cape": (-10, -33)},
        3: {"mail": (-14, -30), "mailArm": (1, -30), "pants": (-11, -19), "shoes": (-15, -11), "lGlove": (-15, -19), "rGlove": (-5, -25), "cape": (-9, -32)},
    },
    "swingO1": {
        0: {"mail": (-10, -28), "mailArm": (-13, -25), "pants": (-8, -20), "shoes": (-11, -9), "cape": (-8, -30)},
        1: {"mail": (-12, -32), "mailArm": (-18, -33), "pants": (-12, -23), "shoes": (-11, -8), "lGlove": (1, -25), "rGlove": (-20, -25), "cape": (-11, -33)},
        2: {"mail": (-37, -27), "mailArm": (-28, -36), "pants": (-36, -21), "shoes": (-37, -6), "lGlove": (-38, -25), "rGlove": (-17, -42), "cape": (-34, -30)},
    },
    "swingO2": {
        0: {"mail": (-13, -31), "mailArm": (-21, -32), "pants": (-12, -20), "shoes": (-17, -5), "lGlove": (-18, -23), "rGlove": (-28, -39), "cape": (-8, -33)},
        1: {"mail": (-18, -30), "mailArm": (-25, -29), "pants": (-16, -22), "shoes": (-21, -6), "rGlove": (-33, -33), "cape": (-12, -32)},
        2: {"mail": (-23, -28), "mailArm": (-9, -28), "pants": (-18, -20), "shoes": (-23, -5), "lGlove": (-30, -29), "rGlove": (2, -20), "cape": (-21, -29)},
    },
    "swingO3": {
        0: {"mail": (-26, -27), "mailArm": (-7, -28), "pants": (-14, -19), "shoes": (-16, -6), "lGlove": (-36, -25), "rGlove": (6, -33), "cape": (-14, -29)},
        1: {"mail": (-28, -30), "mailArm": (-38, -29), "pants": (-27, -22), "shoes": (-26, -8), "rGlove": (-47, -25), "cape": (-28, -31)},
        2: {"mail": (-35, -28), "mailArm": (-38, -25), "pants": (-33, -20), "shoes": (-36, -9), "cape": (-33, -30)},
    },
    "swingOF": {
        0: {"mail": (-20, -32), "pants": (-19, -18), "shoes": (-21, -5), "lGlove": (-22, -18), "rGlove": (7, -29), "cape": (-31, -31)},
        1: {"mail": (-26, -47), "mailAcc": (-20, -30), "pants": (-21, -34), "shoes": (-22, -18), "cape": (-42, -44)},
        2: {"mail": (-44, -38), "pants": (-30, -32), "shoes": (-21, -22), "cape": (-32, -39)},
        3: {"mail": (-54, -30), "mailArm": (-55, -20), "pants": (-53, -18), "shoes": (-55, -8), "lGlove": (-58, -6), "rGlove": (-26, -32), "cape": (-50, -26)},
    },
    "jump": {
        0: {"mail": (-15, -30), "mailArm": (2, -30), "pants": (-15, -20), "shoes": (-22, -13), "lGlove": (-16, -25), "rGlove": (-5, -30), "cape": (-11, -31)},
    },
    "alert": {
        0: {"mail": (-14, -29), "mailArm": (2, -30), "pants": (-12, -17), "shoes": (-16, -5), "rGlove": (-3, -20), "cape": (-13, -30)},
        1: {"mail": (-14, -30), "mailArm": (2, -30), "pants": (-12, -18), "shoes": (-16, -5), "rGlove": (-3, -19), "cape": (-13, -31)},
        2: {"mail": (-14, -31), "mailArm": (2, -31), "pants": (-11, -19), "shoes": (-16, -5), "rGlove": (-3, -18), "cape": (-13, -32)},
    },
}
_CLS_CHAR_FACE_POS = {
    "stand1": {0: (-20, -48), 1: (-20, -48), 2: (-20, -48)},
    "stand2": {0: (-20, -48), 1: (-20, -48), 2: (-20, -48)},
    "walk1": {0: (-20, -48), 1: (-20, -47), 2: (-20, -48), 3: (-20, -47)},
    "walk2": {0: (-20, -48), 1: (-20, -47), 2: (-20, -48), 3: (-20, -47)},
    "swingO1": {0: (-25, -42), 1: (-26, -47), 2: (-53, -41)},
    "swingO2": {0: (-20, -48), 1: (-29, -46), 2: (-33, -43)},
    "swingO3": {0: (-27, -43), 1: (-47, -44), 2: (-50, -42)},
    "swingOF": {0: (-30, -42), 1: (-25, -58), 2: (-45, -54), 3: (-68, -37)},
    "jump": {0: (-20, -46)},
    "alert": {0: (-20, -45), 1: (-20, -46), 2: (-20, -47)},
}

_CLS_CHAR_ANCHOR_INDEX: dict = {"data": None}


def _cls_char_anchor_index() -> dict:
    """读取 vendor/cls_char_anchors.json.gz（WZ 批量抽出的精确 map 索引）。"""
    if _CLS_CHAR_ANCHOR_INDEX.get("data") is not None:
        return _CLS_CHAR_ANCHOR_INDEX["data"]
    p = VENDOR / "cls_char_anchors.json.gz"
    data: dict = {"v": 0, "anchors": {}, "maps": {}}
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            data = raw
    except (OSError, ValueError):
        pass
    _CLS_CHAR_ANCHOR_INDEX["data"] = data
    return data


def _cls_char_anchor_at(index: dict, skin_id: str, action: str, fid: int) -> dict | None:
    ax = (((index.get("anchors") or {}).get(str(skin_id or "")) or {})
          .get(action) or {})
    row = ax.get(str(fid))
    if row is None:
        keys = sorted(ax, key=lambda s: int(s) if s.isdigit() else 0)
        if keys:
            lower = [k for k in keys if k.isdigit() and int(k) <= fid]
            row = ax[lower[-1] if lower else keys[0]]
    return row if isinstance(row, dict) else None


def _cls_char_map_at(index: dict, slot: str, ident: str, anim: str,
                     frame, layer: str) -> dict | None:
    item = (((index.get("maps") or {}).get(slot) or {}).get(str(ident or "")))
    if not isinstance(item, dict):
        return None
    if anim in ("default", "backDefault"):
        row = item.get(anim) or {}
        m = row.get(layer)
        if m is None and frame is not None:
            m = row.get(str(frame))
        return m if isinstance(m, dict) else None
    amap = item.get(anim) or {}
    row = amap.get(str(frame)) if frame is not None else None
    if not isinstance(row, dict):
        row = amap.get("0")
    if not isinstance(row, dict):
        return None
    m = row.get(layer)
    return m if isinstance(m, dict) else None


def _cls_char_layer(rec: dict) -> str:
    """帧逻辑层名：stand1/0/mailArm → mailArm，hairShade/0 → hairShade。"""
    for seg in reversed(str(rec.get("rel") or "").split("/")):
        if seg and not seg.isdigit():
            return seg
    return ""


def _cls_char_layer_ok(slot: str, layer: str) -> bool:
    low = layer.lower()
    if slot == "skin":
        return low in ("body", "arm", "armoverhair")
    if slot in ("coat", "longcoat"):
        return "mail" in low and "arm" not in low
    if slot == "pants":
        return low.startswith("pants")
    if slot == "shoes":
        return low.startswith("shoes")
    if slot == "glove":
        return "glove" in low
    if slot == "cape":
        return "cape" in low or "backpack" in low
    if slot == "shield":
        return low.startswith("shield")
    if slot == "weapon":
        return "weapon" in low
    if slot == "cap":
        return low.startswith("cap")
    return False


def _cls_char_seq_map(detail: dict, action: str, slot: str) -> dict[int, list[dict]]:
    """某部件在一个动作里：客户端帧号 → 该帧的多层列表。"""
    by_frame: dict[int, list[dict]] = {}
    for fr in detail.get("frames") or []:
        if fr.get("anim") != action:
            continue
        layer = _cls_char_layer(fr)
        if _cls_char_layer_ok(slot, layer):
            by_frame.setdefault(int(fr.get("frame") or 0), []).append(fr)
    return by_frame


def _cls_char_action_sequences(detail: dict, action: str, slot: str) -> list[list[dict]] | None:
    """某部件在一个动作里的有序帧组（同帧多层合在一组）。"""
    by_frame = _cls_char_seq_map(detail, action, slot)
    if not by_frame:
        return None
    return [by_frame[k] for k in sorted(by_frame)]


def _cls_char_static(detail: dict, anim: str, layers: tuple[str, ...]) -> list[dict]:
    out = []
    for fr in detail.get("frames") or []:
        if fr.get("anim") == anim and _cls_char_layer(fr) in layers:
            out.append(fr)
    if out:
        return out
    if layers:
        for fr in detail.get("frames") or []:
            if fr.get("anim") == anim:
                out.append(fr)
    return out


def _cls_char_z(layer: str, slot: str) -> int:
    rank = CHAR_ZRANK.get(layer) if "CHAR_ZRANK" in globals() else None
    if rank is not None:
        # 经典客户端导出的披风/背包层名只有 cape/backpack，按背后层画，避免遮住身体。
        if layer in ("cape", "backpack"):
            return CHAR_ZRANK["backCape"]
        return rank
    # 经典客户端的简化层名 → 现代 zmap 对应层
    alias = {"mail": "mailChest", "lGlove": "glove", "rGlove": "glove"}
    if "CHAR_ZRANK" in globals() and layer in alias:
        return CHAR_ZRANK[alias[layer]]
    fallback = {"cape": 40, "body": 62, "pants": 70, "shoes": 69,
                "coat": 78, "longcoat": 78, "glove": 100, "shield": 95,
                "weapon": 96, "head": 102, "face": 110, "hair": 112,
                "cap": 114}
    if layer.startswith("back"):
        return 25
    return fallback.get(slot, 90)


def _cls_char_detail_map(catalog: dict, spec: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for slot in _CLS_CHAR_GROUPS:
        ident = str(spec.get(slot) or "")
        if not ident:
            continue
        group = "skin" if slot == "skin" else slot
        items = (((catalog.get("assets") or {}).get("character") or {}).get(group) or {})
        if ident not in items:
            raise CliError(f"怀旧服人物没有这个部件：{group}/{ident}", 1)
        out[slot] = c_cls_asset_detail("character", group, ident)
    return out


def _cls_char_actions_for(spec: dict, details: dict[str, dict]) -> list[str]:
    fits = []
    for action in _CLS_CHAR_ACTIONS:
        body = _cls_char_action_sequences(details.get("skin") or {}, action, "skin")
        if not body:
            continue
        ok = True
        for slot, d in details.items():
            if slot in ("skin", "hair", "face"):
                continue
            if not _cls_char_action_sequences(d, action, slot):
                ok = False
                break
        if ok:
            fits.append(action)
    return fits


def _cls_char_geom(fr: dict, slot: str, action: str, index: int) -> tuple[int, int]:
    """按客户端锚点把部件帧放到人物坐标系 (0,0 = body 原点) 的左上角。"""
    ox, oy = int(fr.get("ox") or 0), int(fr.get("oy") or 0)
    layer = _cls_char_layer(fr)
    idx = _cls_char_anchor_index()
    an = _cls_char_anchor_at(idx, str(fr.get("_skin") or ""), action, index)
    mp = _cls_char_map_at(idx, slot, str(fr.get("_ident") or ""),
                          str(fr.get("anim") or ""), fr.get("frame"), layer)
    if an:
        nav, neck = an["navel"], an["neck"]
        hn, hb, hand = an["headNeck"], an["headBrow"], an["armHand"]
        if slot == "skin" and layer in ("body", "arm", "armOverHair") and mp is not None:
            nav_map = mp.get("navel") or (nav if layer == "body" else [0, 0])
            return nav[0] - nav_map[0] - ox, nav[1] - nav_map[1] - oy
        if slot == "skin" and layer == "head":
            return neck[0] - hn[0] - ox, neck[1] - hn[1] - oy
        if slot in ("hair", "face", "cap") and mp is not None and "brow" in mp:
            brow = mp["brow"]
            rx = neck[0] - hn[0] + hb[0]
            ry = neck[1] - hn[1] + hb[1]
            return rx - brow[0] - ox, ry - brow[1] - oy
        if slot in ("coat", "longcoat", "pants", "shoes", "glove", "cape") \
                and mp is not None and "navel" in mp:
            nav_map = mp["navel"]
            return nav[0] - nav_map[0] - ox, nav[1] - nav_map[1] - oy
        if slot in ("weapon", "shield") and mp is not None:
            if "handMove" in mp:
                hm = an.get("handMove") or [0, 0]
                a = mp["handMove"]
                return hm[0] - a[0] - ox, hm[1] - a[1] - oy
            if "hand" in mp:
                a = mp["hand"]
                return hand[0] - a[0] - ox, hand[1] - a[1] - oy
            if "navel" in mp:
                a = mp["navel"]
                return nav[0] - a[0] - ox, nav[1] - a[1] - oy
    key = layer
    if key.startswith("backHair") or key.startswith("hair"):
        key = "hair"
    elif key.startswith("cap"):
        key = "hair"
    elif key.startswith("backpack"):
        key = "cape"
    elif key.startswith("mailAcc") or key == "backMailChest":
        key = "mail"

    if slot == "face" and layer == "face":
        ftable = _CLS_CHAR_FACE_POS.get(action) or {}
        frow = ftable.get(index)
        if frow is None and ftable:
            fkeys = sorted(ftable)
            lower = [k for k in fkeys if k <= index]
            frow = ftable[lower[-1] if lower else fkeys[0]]
        if frow:
            return int(frow[0]), int(frow[1])

    # 发型图是紧贴发丝裁出来的：高发型/长刘海不能直接减 origin，否则刘海会
    # 低到盖住眼睛。这里按画布高度还原原客户端的 brow 偏移，让高发顶向上长。
    if slot == "hair" and layer in ("hair", "hairOverHead"):
        atable = _CLS_CHAR_ANCHORS.get(action) or {}
        an = atable.get(index) or atable.get(0) or _CLS_CHAR_DEFAULT_ANCHOR
        neck, hn, hb = an["neck"], an["headNeck"], an["headBrow"]
        rx = neck[0] - hn[0] + hb[0]
        ry = neck[1] - hn[1] + hb[1]
        h = int(fr.get("h") or 0)
        extra_y = max(0, h - (28 if layer == "hairOverHead" else 24))
        return rx - ox, ry - (oy + extra_y)

    # 服装类用「最终落点」：不同衣服/鞋子的 origin 差别很大（例如布鞋 oy=-16、
    # 长靴 oy=5），直接减 origin 会把鞋子甩到脚底下面；客户端 map 锚点的作用
    # 正好是抵消这个 origin 差异，所以这里使用已抵消后的统一落点。
    if slot in ("coat", "longcoat", "pants", "shoes", "glove", "cape"):
        dtable = _CLS_CHAR_DRAW_POS.get(action) or {}
        drow = dtable.get(index)
        if drow is None and dtable:
            keys = sorted(dtable)
            lower = [k for k in keys if k <= index]
            drow = dtable[lower[-1] if lower else keys[0]]
        d = (drow or {}).get(key)
        if d is not None:
            return int(d[0]), int(d[1])

    table = _CLS_CHAR_LAYER_POS.get(action) or {}
    row = table.get(index)
    if row is None and table:
        keys = sorted(table)
        lower = [k for k in keys if k <= index]
        row = table[lower[-1] if lower else keys[0]]
    row = row or {}
    p = row.get(key)
    if p is None and slot in ("hair", "face", "cap"):
        p = row.get("hair")
    if p is None and slot == "skin" and layer == "body":
        p = row.get("body", (0, 0))
    if p is not None:
        return int(p[0]) - ox, int(p[1]) - oy

    table = _CLS_CHAR_ANCHORS.get(action) or {}
    an = table.get(index) or table.get(0) or _CLS_CHAR_DEFAULT_ANCHOR
    navel, neck = an["navel"], an["neck"]
    head_neck, head_brow = an["headNeck"], an["headBrow"]

    if slot == "skin" and layer == "body":
        return -ox, -oy
    if slot == "skin" and layer in ("arm", "armOverHair"):
        mp = _CLS_CHAR_ARM_NAVEL.get((action, index)) or (0, 0)
        return navel[0] - mp[0] - ox, navel[1] - mp[1] - oy
    if slot == "skin":                       # front/head
        return neck[0] - head_neck[0] - ox, neck[1] - head_neck[1] - oy
    if slot in ("hair", "face", "cap"):
        brow = (0, 0) if slot in ("hair", "cap") else (-1, -12)
        rx = neck[0] - head_neck[0] + head_brow[0]
        ry = neck[1] - head_neck[1] + head_brow[1]
        return rx - brow[0] - ox, ry - brow[1] - oy
    if slot in ("coat", "longcoat", "pants", "shoes", "glove", "cape"):
        mp = _CLS_CHAR_NAVEL_MAP.get(layer, (0, 0))
        return navel[0] - mp[0] - ox, navel[1] - mp[1] - oy
    if slot in ("weapon", "shield"):
        hand = an.get("armHand") or (0, 0)
        return hand[0] - ox, hand[1] - oy
    return -ox, -oy


def _cls_char_timeline(details: dict[str, dict], action: str) -> tuple[list[list[dict]], int]:
    body_map = _cls_char_seq_map(details.get("skin") or {}, action, "skin")
    if not body_map:
        raise CliError(f"这套人物没有动作：{action}", 1)
    body_ids = sorted(body_map)
    n = len(body_ids)
    head = _cls_char_static(details.get("skin") or {}, "front", ("head",))
    face = _cls_char_static(details.get("face") or {}, "default", ("face",))
    hair = details.get("hair") or {}
    back = _cls_char_static(hair, "backDefault", ("backHair",))
    front = _cls_char_static(hair, "default", ("hair", "hairOverHead"))
    skin_ident = str((details.get("skin") or {}).get("id") or "")
    face_ident = str((details.get("face") or {}).get("id") or "")
    hair_ident = str(hair.get("id") or "")
    extra = []
    for slot, d in details.items():
        if slot not in ("skin", "hair", "face"):
            smap = _cls_char_seq_map(d, action, slot)
            if smap:
                extra.append((slot, smap, str(d.get("id") or "")))
    out: list[list[dict]] = []
    for i, fid in enumerate(body_ids):
        items: list[tuple[dict, str, str]] = [
            (fr, "skin", skin_ident) for fr in body_map[fid]]
        if action not in ("rope", "ladder"):
            items += [(fr, "skin", skin_ident) for fr in head]
            items += [(fr, "face", face_ident) for fr in face]
            items += [(fr, "hair", hair_ident) for fr in front]
        items += [(fr, "hair", hair_ident) for fr in back]
        for slot, smap, ident in extra:
            row = smap.get(fid)
            if row is None:
                keys = sorted(smap)
                lower = [k for k in keys if k <= fid]
                row = smap[lower[-1] if lower else keys[0]]
            items += [(fr, slot, ident) for fr in row]
        layers = []
        for fr, slot, ident in items:
            wrapped = {**fr, "_slot": slot, "_ident": ident, "_skin": skin_ident}
            dx, dy = _cls_char_geom(wrapped, slot, action, fid)
            layers.append({**wrapped, "_dx": dx, "_dy": dy})
        layers.sort(key=lambda fr: (_cls_char_z(_cls_char_layer(fr), fr.get("_slot") or ""),
                                    int(fr.get("_dy") or 0)))
        out.append(layers)
    return out, n


def _cls_char_compose(spec: dict, action: str = "") -> dict:
    from PIL import Image
    catalog = _cls_asset_catalog()
    details = _cls_char_detail_map(catalog, spec)
    fits = _cls_char_actions_for(spec, details)
    if not fits:
        raise CliError("这套人物没有共同可播放的动作", 1)
    action = action if action in fits else fits[0]
    timeline, n = _cls_char_timeline(details, action)
    flat = [fr for frame in timeline for fr in frame]
    minx = min(int(fr.get("_dx") or 0) for fr in flat)
    miny = min(int(fr.get("_dy") or 0) for fr in flat)
    maxx = max(int(fr.get("_dx") or 0) + int(fr.get("w") or 0) for fr in flat)
    maxy = max(int(fr.get("_dy") or 0) + int(fr.get("h") or 0) for fr in flat)
    bw, bh = max(1, maxx - minx), max(1, maxy - miny)
    stamp = str(catalog.get("stamp") or "")
    sig = json.dumps({"stamp": stamp, "cv": 10, "spec": spec, "action": action},
                     ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha1(sig.encode("utf-8")).hexdigest()
    outdir = CLS_CHAR_COMPOSITES / digest[:2] / digest
    outdir.mkdir(parents=True, exist_ok=True)
    frames = []
    for i, layers in enumerate(timeline):
        p = outdir / f"{i:03d}.png"
        if not p.is_file():
            canvas = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
            for fr in layers:
                src = _cls_frame_disk_hit(str(fr.get("img_key") or fr.get("key") or ""))
                if src is None:
                    src = c_cls_frame_png(str(fr.get("img_key") or fr.get("key") or ""))
                with Image.open(src) as im:
                    canvas.alpha_composite(im.convert("RGBA"),
                                           (int(fr.get("_dx") or 0) - minx,
                                            int(fr.get("_dy") or 0) - miny))
            tmp = p.with_suffix(f".{os.getpid()}.tmp")
            canvas.save(tmp, format="PNG", compress_level=1)
            os.replace(tmp, p)
        frames.append({"action": action, "index": i, "w": bw, "h": bh,
                       "ox": -minx, "oy": -miny, "delay": 120,
                       "url": f"/api/cls/character/frame?d={digest}&i={i}"})
    return {"spec": spec, "action": action, "actions": fits,
            "count": n, "frames": frames, "digest": digest,
            "bounds": {"x": minx, "y": miny, "w": bw, "h": bh}}


def _cls_char_pick(catalog: dict, group: str, slot: str, action: str,
                   rows: list[dict], rng) -> tuple[str, str, dict] | None:
    rows = list(rows)
    rng.shuffle(rows)
    for ent in rows:
        ident = str(ent.get("id") or "")
        if not ident:
            continue
        try:
            d = c_cls_asset_detail("character", group, ident)
        except CliError:
            continue
        if slot == "face":
            visible = bool(_cls_char_static(d, "default", ("face",)))
        else:
            visible = bool(_cls_char_action_sequences(d, action, slot))
        if visible:
            return ident, str(ent.get("name") or ""), d
    return None


def c_cls_character_random(action: str = "") -> dict:
    import random
    rng = random.SystemRandom()
    catalog = _cls_asset_catalog()
    groups = ((catalog.get("assets") or {}).get("character") or {})

    def rows(group: str) -> list[dict]:
        return [{"id": ident, **(ent or {})}
                for ident, ent in (groups.get(group) or {}).items()]

    want = action if action in _CLS_CHAR_ACTIONS else rng.choices(
        ["stand1", "stand2", "walk1", "swingO1"], [5, 2, 2, 3])[0]
    skin = _cls_char_pick(catalog, "skin", "skin", want, rows("skin"), rng)
    if skin is None:
        raise CliError("怀旧服人物缺少肤色素材", 1)
    gender = rng.choice(["male", "female"])
    face_rows = [x for x in rows("face")
                 if ("男" in str(x.get("name") or "")) == (gender == "male")]
    face = _cls_char_pick(catalog, "face", "face", want, face_rows, rng)
    hair_rows = rows("hair")
    rng.shuffle(hair_rows)
    hair = None
    for ent in hair_rows:
        try:
            d = c_cls_asset_detail("character", "hair", str(ent["id"]))
        except CliError:
            continue
        if _cls_char_static(d, "default", ("hair", "hairOverHead")):
            hair = (str(ent["id"]), str(ent.get("name") or ""), d)
            break
    if hair is None or face is None:
        raise CliError("怀旧服人物缺少脸/发型素材", 1)
    spec = {"skin": skin[0], "hair": hair[0], "face": face[0], "gender": gender,
            "cap": "", "coat": "", "pants": "", "longcoat": "",
            "shoes": "", "glove": "", "cape": "", "shield": "", "weapon": ""}
    items = {"skin": {"id": skin[0], "name": skin[1]},
             "hair": {"id": hair[0], "name": hair[1]},
             "face": {"id": face[0], "name": face[1]}}
    chosen_long = rng.random() < .25
    slots = ("longcoat",) if chosen_long else ("coat", "pants")
    for slot in slots:
        picked = _cls_char_pick(catalog, slot, slot, want, rows(slot), rng)
        if picked is None and slot == "longcoat":
            chosen_long = False
            slots = ("coat", "pants")
            picked = _cls_char_pick(catalog, slot, slot, want, rows(slot), rng)
        if picked is None:
            raise CliError(f"怀旧服没有可用于 {want} 的 {slot} 素材", 1)
        spec[slot] = picked[0]
        items[slot] = {"id": picked[0], "name": picked[1]}
    for slot in ("shoes", "glove", "cape", "weapon"):
        picked = _cls_char_pick(catalog, slot, slot, want, rows(slot), rng)
        if picked is None:
            raise CliError(f"怀旧服没有可用于 {want} 的 {slot} 素材", 1)
        spec[slot] = picked[0]
        items[slot] = {"id": picked[0], "name": picked[1]}
    if rng.random() < .22:
        picked = _cls_char_pick(catalog, "cap", "cap", want, rows("cap"), rng)
        if picked:
            spec["cap"] = picked[0]
            items["cap"] = {"id": picked[0], "name": picked[1]}
    if rng.random() < .18:
        picked = _cls_char_pick(catalog, "shield", "shield", want, rows("shield"), rng)
        if picked:
            spec["shield"] = picked[0]
            items["shield"] = {"id": picked[0], "name": picked[1]}
    out = _cls_char_compose(spec, want)
    out.update(items=items, gender=gender,
               gender_label="男" if gender == "male" else "女")
    return out


def c_cls_character_compose(spec: dict, action: str = "") -> dict:
    spec = {k: str((spec or {}).get(k) or "")
            for k in (*_CLS_CHAR_GROUPS, "gender")}
    return _cls_char_compose(spec, str(action or ""))


def c_cls_character_frame(digest: str, index: int) -> Path:
    digest = str(digest or "")
    if not re.fullmatch(r"[0-9a-f]{40}", digest):
        raise CliError("character frame digest 不合法", 2)
    p = CLS_CHAR_COMPOSITES / digest[:2] / digest / f"{max(0, int(index)):03d}.png"
    if not p.is_file():
        raise CliError("人物合成帧不存在", 1)
    return p


def c_cls_character_export(spec: dict, action: str = "") -> dict:
    d = c_cls_character_compose(spec, action)
    digest = d.get("digest") or ""
    src = CLS_CHAR_COMPOSITES / digest[:2] / digest
    outdir = EXPORTS / "chars" / "classic" / ("random_" + digest[:10])
    if outdir.exists():
        drop_dir(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    for i in range(int(d.get("count") or 0)):
        p = src / f"{i:03d}.png"
        if p.is_file():
            (outdir / p.name).write_bytes(p.read_bytes())
    (outdir / "manifest.json").write_text(
        json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"dir": str(outdir), "count": int(d.get("count") or 0),
            "preview": str(outdir / "000.png"),
            "preview_url": "/exports/chars/classic/random_" + digest[:10] + "/000.png"}


def _safe_path_rel(value: str) -> str:
    parts = [p for p in re.split(r"[/\\]+", str(value or "")) if p not in ("", ".", "..")]
    return "/".join(parts)


def _cls_asset_outdir(cat: str, group: str, ident: str, name: str, bulk: bool = False) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", str(name or "")).strip("_")
    ident_safe = _safe_path_rel(ident).replace("/", "_") or "asset"
    folder = f"{ident_safe}_{safe}" if bulk and safe else ident_safe
    if cat == "mob":
        return EXPORTS / "mobs" / folder
    if cat == "pet":
        return EXPORTS / "pets" / folder
    if cat == "skill":
        gsafe = _safe_path_rel(group).replace("/", "_") or "skill"
        return EXPORTS / "skills" / gsafe / folder
    if cat == "character":
        gsafe = _safe_path_rel(group).replace("/", "_") or "part"
        return EXPORTS / "chars" / "classic" / gsafe / folder
    gsafe = _safe_path_rel(group).replace("/", "_") or "effect"
    return EXPORTS / "effects" / gsafe / folder


def _cls_export_one(cat: str, group: str, ident: str, layer: str = "",
                    bulk: bool = False) -> dict:
    cat = _cls_cat(cat)
    detail = c_cls_asset_detail(cat, group, ident)
    if cat in ("skill", "effect"):
        seqs = detail.get("manifest", {}).get("seqs") or []
        if layer:
            seqs = [q for q in seqs if q.get("layer") == layer]
        frames = [{**fr, "anim": q.get("name") or "", "seq": q.get("name") or ""}
                  for q in seqs for fr in q.get("frames") or []]
    else:
        frames = list(detail.get("frames") or [])
    if not frames:
        if layer:
            return {"dir": "", "count": 0, "category": cat,
                    "group": group, "id": ident,
                    "name": detail.get("name") or "", "seqs": [], "pngs": []}
        raise CliError("这个素材没有可导出的帧", 1)
    outdir = _cls_asset_outdir(cat, group, ident, detail.get("name") or "", bulk=bulk)
    if outdir.exists():
        drop_dir(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    written = []
    for fr in frames:
        key = fr.get("img_key") or fr.get("key") or ""
        if not key:
            continue
        rel = _safe_path_rel(fr.get("file") or (fr.get("rel") or "") + ".png")
        if not rel:
            continue
        dst = outdir / rel
        hit = _cls_frame_disk_hit(key)
        if hit is not None:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(hit.read_bytes())
            written.append((fr, rel))
            continue
        im = _cls_frame_image(key)
        if im is None:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        im.save(dst, format="PNG")
        written.append((fr, rel))
    if not written:
        raise CliError("所有帧都读取失败", 1)
    manifest = {"version": 1, "source": "classic", "category": cat,
                "group": group, "id": ident, "name": detail.get("name") or "",
                "stamp": _cls_asset_catalog().get("stamp") or "",
                "count": len(written), "frames": []}
    for fr, rel in written:
        manifest["frames"].append({
            "anim": fr.get("anim") or "", "frame": fr.get("frame") or 0,
            "file": rel, "w": fr.get("w") or 0, "h": fr.get("h") or 0,
            "ox": fr.get("ox") or 0, "oy": fr.get("oy") or 0,
            "delay": fr.get("delay") or 120,
        })
    if cat == "skill":
        kept = set(q.get("name") for q in seqs)
        manifest["seqs"] = [q for q in detail.get("manifest", {}).get("seqs") or []
                            if q.get("name") in kept]
    (outdir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    csv_path = outdir / "manifest.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        wr = csv.writer(fh)
        if cat == "mob":
            wr.writerow(["mob", "anim", "frame", "file", "w", "h", "ox", "oy", "delay"])
            for fr, rel in written:
                wr.writerow([ident, fr.get("anim") or "", fr.get("frame") or 0, rel,
                             fr.get("w") or 0, fr.get("h") or 0,
                             fr.get("ox") or 0, fr.get("oy") or 0,
                             fr.get("delay") or 120])
        elif cat == "pet":
            wr.writerow(["id", "name", "anim", "frame", "file", "w", "h",
                         "ox", "oy", "delay"])
            for fr, rel in written:
                wr.writerow([ident, detail.get("name") or "", fr.get("anim") or "",
                             fr.get("frame") or 0, rel, fr.get("w") or 0,
                             fr.get("h") or 0, fr.get("ox") or 0,
                             fr.get("oy") or 0, fr.get("delay") or 120])
        else:
            wr.writerow(["group", "id", "name", "anim", "frame", "file",
                         "w", "h", "ox", "oy", "delay"])
            for fr, rel in written:
                wr.writerow([group, ident, detail.get("name") or "",
                             fr.get("anim") or "", fr.get("frame") or 0, rel,
                             fr.get("w") or 0, fr.get("h") or 0,
                             fr.get("ox") or 0, fr.get("oy") or 0,
                             fr.get("delay") or 120])
    return {"dir": str(outdir), "count": len(written),
            "category": cat, "group": group, "id": ident,
            "name": detail.get("name") or "",
            "seqs": [q.get("name") for q in (seqs if cat in ("skill", "effect") else [])
                     if q.get("name")],
            "pngs": ["/exports/" + (outdir / rel).relative_to(EXPORTS).as_posix()
                     for _, rel in written[:200]]}


def c_cls_asset_export(cat: str, group: str = "", ident: str = "",
                       layer: str = "") -> dict:
    with _assetx_lock:
        return _cls_export_one(cat, group, ident, layer=layer)


def c_cls_assets_export_all_start(cat: str, group: str = "") -> dict:
    cat = _cls_cat(cat)
    catalog = _cls_asset_catalog()
    groups = ((catalog.get("assets") or {}).get(cat) or {})
    if group:
        groups = {group: groups.get(group) or {}}
    todo = [(gname, ident, int(ent.get("frames") or 0))
            for gname, items in groups.items() for ident, ent in items.items()]
    with _assetx_lock:
        if _assetxjob["running"]:
            raise CliError("已有怀旧服素材导出任务", 1)
        if not todo:
            raise CliError("这个类别没有素材", 1)
        total = sum(n for _, _, n in todo)
        from vendor.clsassets import CATEGORY_LABELS
        _assetxjob.update(running=True, error="", done=0, total=max(1, total),
                          stage=f"导出怀旧服{CATEGORY_LABELS.get(cat, cat)}…",
                          result=None)

    def work():
        try:
            files = 0
            dirs = []
            for gname, ident, nframes in todo:
                with _assetx_lock:
                    try:
                        r = _cls_export_one(cat, gname, ident, bulk=True)
                        files += int(r.get("count") or 0)
                        dirs.append(r.get("dir") or "")
                    except Exception:          # noqa: BLE001 - 单个素材失败不中断全库
                        pass
                _assetxjob["done"] = min(_assetxjob["total"],
                                         _assetxjob["done"] + nframes)
            _assetxjob["result"] = {"count": files, "assets": len(todo),
                                    "dir": str(EXPORTS), "dirs": dirs[:20]}
            _assetxjob["stage"] = f"完成：{files} 帧"
        except Exception as exc:           # noqa: BLE001
            _assetxjob["error"] = str(exc)
        finally:
            _assetxjob["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return {"started": True, "assets": len(todo), "frames": total}


# ---------------------------------------------------------------- 掉落物（图鉴 + 地图合成）

CLS_ICONS = CACHE / "cls-icons"          # 掉落物图标 PNG + index.json
CLS_ICONS_VER = 2                         # 2 = 区分 1×1 占位图标与真实失败
_ICON_CAT = {1: "equip", 2: "consume", 3: "install", 4: "etc", 5: "pet"}
_drops_cache: dict = {}
_itemnames_cache: dict = {}
_iconsjob: dict = {"running": False, "error": "", "done": 0, "total": 0, "stage": ""}
_icons_lock = threading.Lock()
_icons_file_hash_memo: dict = {}


def _drops() -> dict:
    """vendor/drops.json：mobid(int) → [{i, q:[min,max], c:chance}]。

    JSON 对象键只能是字符串，装载时统一转回 int（查表方都拿 int 来）。
    """
    if not _drops_cache:
        try:
            raw = json.loads(
                (VENDOR / "drops.json").read_text(encoding="utf-8"))
            for k, v in raw.items():
                try:
                    _drops_cache[int(k)] = v
                except (TypeError, ValueError):
                    continue
        except (OSError, ValueError):
            pass
    return _drops_cache


def _itemnames() -> dict:
    """vendor/itemnames.json：zfill8 itemid → {name, desc}。"""
    if not _itemnames_cache:
        try:
            _itemnames_cache.update(json.loads(
                (VENDOR / "itemnames.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return _itemnames_cache


def _cls_icons_stamp() -> str:
    """掉落图标库的有效性戳：注册表戳 + drops/itemnames 的 mtime。"""
    parts = []
    try:
        with gzip.open(WZJS_REG, "rt", encoding="utf-8") as f:
            # 注册表有 60 万条、几十 MB；这里只要顶层的 stamp。读前 1 KB
            # 就够，避免每次 /api/state 都把整张注册表解压一遍（首屏会卡
            # 好几秒），真正需要帧数据时再完整加载。
            head = f.read(1024)
        m = re.search(r'"stamp"\s*:\s*"([^"]*)"', head)
        parts.append(f"reg:{m.group(1) if m else ''}")
    except (OSError, ValueError):
        parts.append("reg:none")
    for p in (VENDOR / "drops.json", VENDOR / "itemnames.json"):
        try:
            st = p.stat()
            key = (p.name, st.st_size)
            digest = _icons_file_hash_memo.get(key)
            if digest is None:
                digest = hashlib.sha1(p.read_bytes()).hexdigest()[:16]
                _icons_file_hash_memo[key] = digest
            # 打包后每次启动都会解到新的临时目录，mtime 不稳定；用内容哈希。
            parts.append(f"{p.name}:{digest}")
        except OSError:
            parts.append(f"{p.name}:none")
    return "|".join(parts)


def _cls_icons_ready() -> bool:
    try:
        d = json.loads((CLS_ICONS / "index.json").read_text(encoding="utf-8"))
        return (d.get("ver") == CLS_ICONS_VER and bool(d.get("icons"))
                and d.get("stamp") == _cls_icons_stamp())
    except (OSError, ValueError):
        return False


def _cls_icons_state() -> dict:
    return {"dir": str(_cls_w_dir()) if _cls_w_dir() else None,
            "ready": _cls_icons_ready(),
            "building": _iconsjob["running"],
            "done": _iconsjob.get("done", 0),
            "total": _iconsjob.get("total", 0),
            "stage": _iconsjob.get("stage", ""),
            "error": _iconsjob.get("error", "")}


def _cls_icons_build(log=None) -> None:
    """后台任务：从 spritesheet 注册表提取全部 `info/icon` 帧 → .cache\\cls-icons\\。

    图标键两形态（id 都取倒数第二段）：
      Item/<类>/<目录>/<8位id>/info/icon   —— 道具（含 inlink 补齐的红药水等）
      Character/<部位>/<8位id>/info/icon   —— 装备（穿戴贴图的图鉴头像）
    只提取**有名字或有怪掉落**的（itemnames.json / drops.json 里查得到），
    避免 UI/技能杂项把图鉴撑爆。按 bundle+贴图排序遍历，BundleTex 的
    FIFO 大图缓存不会来回重解码。
    """
    if not _icons_lock.acquire(blocking=False):
        return
    try:
        w = _cls_w_dir()
        if w is None:
            raise CliError("找不到怀旧服数据（…\\mxdclassic\\Maplestory_Classic_Data\\"
                           "StreamingAssets\\aa）", 1)
        reg = _wzjs_registry(w, progress=lambda s, d, t:
                             _iconsjob.update(stage=f"注册表 {s}"))
        names = _itemnames()
        drops = _drops()
        rev: dict[int, list] = {}          # itemid → [mobid]（哪些怪掉）
        for mob, items in drops.items():
            for e in items:
                rev.setdefault(int(e["i"]), []).append(int(mob))
        want = set(names) | {f"{i:08d}" for i in rev}
        # 只取 Item/ 与 Character/ 的图标键；键 = <wzpath>/<sub>/info/icon，
        # 所以 id 在倒数第三段（倒数第二段恒为 "info"）：
        #   Item/<类>/<目录>/<id>/info/icon、Character/<部位>/<id>/info/icon。
        # Skill/<id>/info/icon 同理取 [-3]，但不在图鉴范围。
        todo = sorted((k for k in reg
                       if k.endswith("/info/icon")
                       and (k.startswith("Item/") or k.startswith("Character/"))
                       and k.split("/")[-3] in want),
                      key=lambda k: (reg[k]["b"], reg[k]["t"], reg[k]["y"], reg[k]["x"]))
        _iconsjob.update(running=True, error="", done=0, total=len(todo),
                         stage="提取掉落物图标")
        CLS_ICONS.mkdir(parents=True, exist_ok=True)
        from vendor.clsmap import BundleTex
        tex = BundleTex(w)
        icons: dict[str, dict] = {}
        placeholders: set[str] = set()
        failed: set[str] = set()
        for k in todo:
            iid = k.split("/")[-3]
            png = CLS_ICONS / f"{iid}.png"
            try:
                if not png.is_file():
                    im = tex.frame(reg[k])
                    if im is None:
                        failed.add(iid)
                    elif im.width <= 1 or im.height <= 1:
                        # 客户端里有一部分未启用道具的 icon 就是 1×1 占位矩形，
                        # 不是提取失败，不进图鉴即可。
                        placeholders.add(iid)
                    else:
                        im.save(png)
                if png.is_file():
                    # 类别看**真实 id** 首位（zfill8 的 "02000000" 首位是 0，会全成 other）
                    cat = _ICON_CAT.get(int(str(int(iid))[0]), "other")
                    icons[iid] = {
                        "n": (names.get(iid) or {}).get("name", ""),
                        "c": cat,
                        "m": sorted(rev.get(int(iid), []))}
                elif iid not in placeholders:
                    failed.add(iid)
            except Exception:                     # noqa: BLE001
                failed.add(iid)
            _iconsjob["done"] += 1
        idx = {"ver": CLS_ICONS_VER, "stamp": _cls_icons_stamp(), "icons": icons,
               "placeholders": sorted(placeholders),
               "failed": sorted(failed)}
        # ---- 金币掉落贴图（Item/Special/0900/0900000X/info/iconRaw/N，4 帧旋转动画）----
        # 客户端 MapDrops.cpp：>49 金币 / >99 捆 / >999 袋，掉落合成按金额选档。
        # 帧键是 …/iconRaw/N（不以 info/icon 结尾），上面主循环扫不到，单独提。
        meso_ok = []
        for tier in range(4):
            for fr in range(4):
                k = f"Item/Special/0900/0900000{tier}/info/iconRaw/{fr}"
                if k not in reg:
                    continue
                p = CLS_ICONS / f"meso_{tier}_{fr}.png"
                try:
                    if not p.is_file():
                        im = tex.frame(reg[k])
                        if im is not None:
                            p.parent.mkdir(parents=True, exist_ok=True)
                            im.save(p)
                    if p.is_file():
                        meso_ok.append(tier)
                        break              # 每档取到一帧就够（合成时随机档位）
                except Exception:           # noqa: BLE001
                    pass
        if meso_ok:
            idx["meso_tiers"] = sorted(set(meso_ok))
        tmp = CLS_ICONS / "index.tmp"
        tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CLS_ICONS / "index.json")
        msg = f"掉落物图标库完成：{len(icons)} 个图标"
        if placeholders:
            msg += f"（跳过 {len(placeholders)} 个 1×1 占位图标）"
        if failed:
            msg += f"（{len(failed)} 个提取失败）"
        if log:
            log(msg)
        _iconsjob["stage"] = msg
    except Exception as exc:                       # noqa: BLE001
        _iconsjob["error"] = str(exc)
    finally:
        _iconsjob["running"] = False
        _icons_lock.release()


def c_cls_icons() -> dict:
    """掉落物图鉴：只读转换阶段生成的图标库，不在浏览时临时提取。"""
    if not _cls_icons_ready():
        return {"ready": False, "running": _iconsjob["running"],
                "building": _iconsjob["running"],
                "done": _iconsjob["done"], "total": _iconsjob["total"],
                "stage": (_iconsjob["stage"] if _iconsjob["running"]
                          else "未构建，请先点「转换怀旧服素材」")}
    d = json.loads((CLS_ICONS / "index.json").read_text(encoding="utf-8"))
    cn = _cls_itemnames()                    # 怀旧服中文名优先（index 里是英文名）
    icons = [{"id": iid,
              "name": cn.get(str(int(iid))) or v["n"],
              "cat": v["c"], "mobs": v["m"]}
             for iid, v in d["icons"].items()]
    icons.sort(key=lambda r: r["id"])
    return {"ready": True, "icons": icons}


def c_cls_icon_png(iid: str) -> Path:
    p = CLS_ICONS / f"{iid}.png"
    if not p.is_file():
        raise CliError(f"图标 {iid} 不存在（图鉴还没建好？）", 2)
    return p


_drops_api_cache: dict = {}


def c_cls_drops() -> dict:
    """掉落表（正向）：mobid(去前导零字符串) → [{i, n, c, w}]。

    页面叠加层「显示掉落」用（与怪物立绘叠加同款纯前端随机摆放）：
    i 是 8 位 zfill 道具 id，直接拼 /api/cls/icon/&lt;i&gt; 取图标；
    w 是图标真实像素宽（前端按原生尺寸画——以前统一拉成 26px 宽，
    金币更是被固定画成 32px，比真机 20~23px 大一圈）；
    只下发**图标已提取**的道具（没图标的掉出来也看不见）；
    meso 是金币贴图档位 → [w,h]（各档原生尺寸不同：铜板/金币 23、捆 31、袋 32）；
    meso_q 是 mobid → 金币金额 [min,max]（drops.json 里 i=0 条目的 q 区间，
    没条目的怪不掉金币——低级图撒钱袋子就是这么来的）。
    掉落表真源是服务端（vendor/drops.json，gen-drops.py 生成）。
    """
    stamp = _cls_icons_stamp()
    if _drops_api_cache.get("stamp") == stamp and _drops_api_cache.get("drops"):
        return _drops_api_cache
    names = _itemnames()
    cn = _cls_itemnames()                    # 怀旧服中文名优先，退服务端英文名
    sz_cache: dict[str, tuple[int, int]] = {}

    def _icon_size(iid: str) -> tuple[int, int]:
        if iid not in sz_cache:
            try:
                from PIL import Image
                with Image.open(CLS_ICONS / f"{iid}.png") as im:
                    sz_cache[iid] = im.size
            except Exception:                  # noqa: BLE001
                sz_cache[iid] = (26, 26)
        return sz_cache[iid]

    out: dict[str, list] = {}
    meso_q: dict[str, list] = {}
    for mob, items in _drops().items():
        rows = []
        for e in items:
            iid = int(e.get("i") or 0)
            if iid == 0:                       # 金币条目：金额区间真源
                q = e.get("q") or []
                if len(q) == 2 and q[1] > 0:
                    meso_q[str(mob)] = [max(1, int(q[0])), int(q[1])]
                continue
            if iid <= 0 or not (CLS_ICONS / f"{iid:08d}.png").is_file():
                continue
            rows.append({"i": f"{iid:08d}",
                         "n": (cn.get(str(iid))
                               or (names.get(f"{iid:08d}") or {}).get("name", "")),
                         "c": e.get("c", 0),
                         "w": _icon_size(f"{iid:08d}")[0]})
        out[str(mob)] = rows     # 掉落表里的怪全下发：没带图标道具的
                                # 也要能单独掉金币（前端按 meso_q/等级画）
    meso = {}
    for t in range(4):
        p = CLS_ICONS / f"meso_{t}_0.png"
        if p.is_file():
            meso[t] = _icon_size(f"meso_{t}_0")
    _drops_api_cache.clear()
    _drops_api_cache.update({"drops": out, "meso": meso, "meso_q": meso_q,
                             "stamp": stamp})
    return _drops_api_cache


def _build_portal_sheet(w: Path, reg: dict) -> Path | None:
    """从怀旧服 spritesheet 提取客户端传送门动画，拼成前端用的透明精灵图。

    素材路径 = Map/Obj/insideRI/inside0/portal/0/0..7（游戏内竖光门 8 帧）；
    按注册表的 px/py 轴心统一比例、底边对齐，避免逐帧高度不同造成跳动。
    """
    from PIL import Image
    from vendor.clsmap import BundleTex
    prefix = "Map/Obj/insideRI/inside0/portal/0/"
    items: list[tuple[int, dict]] = []
    for key, entry in reg.items():
        if not key.startswith(prefix):
            continue
        try:
            items.append((int(key.rsplit("/", 1)[-1]), entry))
        except ValueError:
            continue
    items.sort()
    if len(items) < 2:
        return None
    tex = BundleTex(w)
    frame_w, frame_h, scale = 90, 256, 1.0
    frames = []
    for _, entry in items:
        im = tex.frame(entry)
        if im is None:
            continue
        im = im.convert("RGBA")
        nw = max(1, round(im.width * scale))
        nh = max(1, round(im.height * scale))
        small = im.resize((nw, nh), Image.Resampling.LANCZOS)
        ox = round(im.width * float(entry.get("px") or 0) * scale)
        canvas = Image.new("RGBA", (frame_w, frame_h), (0, 0, 0, 0))
        canvas.alpha_composite(small, (frame_w // 2 - ox, frame_h - nh))
        frames.append(canvas)
    if len(frames) < 2:
        return None
    sheet = Image.new("RGBA", (frame_w * len(frames), frame_h), (0, 0, 0, 0))
    for index, frame in enumerate(frames):
        sheet.alpha_composite(frame, (index * frame_w, 0))
    PORTAL_SHEET.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(PORTAL_SHEET)
    return PORTAL_SHEET


def _wzjs_build(log=None) -> None:
    """后台任务：注册表 + 1750 张 WZJS 地图 → .cache\\wzjs-map\\<id>\\。

    断点续跑：每转完一张就把进度写进 built.json（中断重跑只补缺的图）；
    单张失败不中断（记进 errs，最后汇总）。解码 atlas 按 FIFO 限内存
    （BundleTex.MAX_BYTES），全库转换摸到几百张贴图不会把 RAM 撑爆。
    """
    if not _wzjs_lock.acquire(blocking=False):
        return
    try:
        w = _cls_w_dir()
        if w is None:
            raise CliError("找不到怀旧服数据（…\\mxdclassic\\Maplestory_Classic_Data\\"
                           "StreamingAssets\\aa）—— 工作区选 mxdclassic 或安装根目录", 1)
        try:
            import UnityPy  # noqa: F401
        except ImportError:
            raise CliError("缺 UnityPy —— 先跑 python scripts\\deps.py（依赖装在 .pylibs\\）", 1)
        _wzjsjob.update(running=True, error="", done=0, total=0,
                        stage="扫描 spritesheet 注册表")
        reg = _wzjs_registry(
            w, progress=lambda s, d, t: _wzjsjob.update(stage=s))
        if not reg:
            raise CliError("spritesheet 注册表是空的（12 个包一个描述符都没解到）"
                           "—— 客户端结构变了？", 1)
        try:
            _build_portal_sheet(w, reg)
        except Exception as exc:                # noqa: BLE001
            if log:
                log(f"传送门动画素材提取失败：{type(exc).__name__}: {exc}")
        stamp = _wzjs_stamp(w)
        built: dict = {"stamp": stamp, "ver": WZJS_VER, "mver": WZJS_MVER,
                       "ids": [], "errs": {}, "mobs": []}
        stale = False                     # 旧版图库：img/ 里的 PNG 是按错的 atlas 裁的
        remap = False                     # map.json 语义过期：重转条目，贴图保留
        try:
            old = json.loads(WZJS_BUILT.read_text(encoding="utf-8"))
            if old.get("stamp") == stamp and old.get("ver") == WZJS_VER:
                built = {"stamp": stamp, "ver": WZJS_VER, "mver": WZJS_MVER,
                         "ids": list(old.get("ids") or []),
                         "errs": dict(old.get("errs") or {}),
                         "mobs": list(old.get("mobs") or [])}
                if old.get("mver") != WZJS_MVER:
                    remap = True
                    built["ids"] = []
                    built["mobs"] = []
            elif old.get("stamp") == stamp:
                stale = True
                remap = True
        except (OSError, ValueError):
            pass
        from vendor.clsmap import BundleTex, ClsMapSource
        src = ClsMapSource(w, reg)
        tex = BundleTex(w)
        names = _cls_names()
        done = set(built["ids"])
        todo = [i for i in src.map_ids() if i not in done]
        _wzjsjob.update(total=len(done) + len(todo), done=len(done),
                        stage="解析 WZJS 地图")
        for mid in todo:
            try:
                mm = src.convert(mid, WZJS_MAP / mid, tex, names, overwrite=stale)
                built["ids"].append(mid)
                if any((l or {}).get("type") == "m" for l in mm.get("life") or []):
                    built["mobs"].append(mid)
            except Exception as e:              # noqa: BLE001
                built["errs"][mid] = f"{type(e).__name__}: {str(e)[:200]}"
            _wzjsjob["done"] += 1
            try:
                tmp = WZJS_BUILT.with_suffix(".tmp")
                tmp.write_text(json.dumps(built, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, WZJS_BUILT)
            except OSError:
                pass
        if not built["ids"]:
            first = next(iter(built["errs"].values()), "")
            raise CliError(f"WZJS 地图全转失败（{len(built['errs'])} 张）：{first}", 1)
        msg = (f"怀旧服大图库完成：{len(built['ids'])} 张"
               + (f"（{len(built['errs'])} 张失败，明细 {WZJS_BUILT}）"
                  if built["errs"] else ""))
        if log:
            log(msg)
        _wzjsjob["stage"] = msg
    except Exception as exc:                    # noqa: BLE001
        _wzjsjob["error"] = str(exc)
    finally:
        _wzjsjob["running"] = False
        _wzjs_lock.release()


def c_cls_maps() -> dict:
    """怀旧服地图列表：优先 WZJS 大图库（1750 张，可渲染大图），
    没建好再退回小地图库的 523 张 canvas × 本地名表（1838 张）。

    WZJS 模式的行可以直接渲染完整地图（/api/map/export 带 cls=1）；
    canvas 模式只有小图可看。mod=同 id 在现代库里也存在（可以跳过去看）。
    """
    names = _cls_names()
    try:
        modern = set(c_maps()["maps"])
    except Exception:                              # noqa: BLE001
        modern = set()
    if _wzjs_ready():
        built = json.loads(WZJS_BUILT.read_text(encoding="utf-8"))
        mobs = set(_wzjs_mob_ids())
        out = []
        for mid in sorted(built.get("ids") or []):
            n = names.get(mid.lstrip("0") or "0") or {}
            out.append({"id": mid, "street": n.get("street", ""),
                        "name": n.get("name", ""), "desc": n.get("desc", ""),
                        "mob": mid in mobs,
                        "mod": mid.zfill(9) in modern})
        return {"maps": out, "names": len(names), "wzjs": True,
                "wzjs_stale": False,
                "life_maps": sorted(mobs), "mob_lv": _wzjs_map_lv()}
    if not _cls_ready():
        raise CliError("怀旧服小地图库还没建好 —— 数据源面板点「⬇ 转换缺失数据」", 1)
    idx = json.loads((CLS_MMIDX / "index.json").read_text(encoding="utf-8"))
    out = []
    for mid in sorted(idx):
        n = names.get(mid.lstrip("0") or "0") or {}
        ent = idx[mid] or {}
        out.append({"id": mid, "street": n.get("street", ""), "name": n.get("name", ""),
                    "desc": n.get("desc", ""), "w": ent.get("cw"), "h": ent.get("ch"),
                    "mod": mid in modern})
    # 建过（built.json 里有 id）但现在不就绪 → 客户端资源包变化/工具升级，
    # 前端显示「资源库已变化，需要重建」按钮而不是「还没建过」
    stale = False
    try:
        stale = bool(json.loads(WZJS_BUILT.read_text(encoding="utf-8")).get("ids"))
    except (OSError, ValueError):
        pass
    return {"maps": out, "names": len(names), "wzjs": False,
            "wzjs_stale": stale, "mob_lv": None}


def c_cls_tables() -> dict:
    """怀旧服 Mob/Skill 名单（前端筛选用）+ 库状态。"""
    t = _cls_tables()
    return {"ready": _cls_ready(), "mob": t["mob"], "skill": t["skill"]}


def _cls_bundle_meta() -> Path | None:
    """上次用过的来源 bundle（还在且 mtime 没变就复用，免去全包探测）。"""
    try:
        meta = json.loads((CLS_MMIDX / "index.meta.json").read_text(encoding="utf-8"))
        b = Path(meta["bundle"])
        if b.is_file() and b.stat().st_mtime == meta.get("mtime"):
            return b
    except (OSError, ValueError, KeyError):
        pass
    return None


def _cls_build() -> None:
    """后台线程：定位 canvas atlas → 提取 523 张透明 PNG → 建找图签名。

    bundle 里的 canvas 存在一张大 spritesheet atlas 上（透明区 RGB 是相邻贴图
    的杂色），所以提取必须按 alpha 裁内容区、RGB 预乘 alpha（透明=黑，和找图
    匹配的底色约定一致），PNG 保留透明通道给人看。
    bundle 定位：压缩存储没法快扫字符串，只能 UnityPy 开包——按体积从大到小
    试（canvas atlas 是最大的那个），找到就记进 meta，之后复用不再探测。
    """
    if not _cls_lock.acquire(blocking=False):
        return
    try:
        import struct
        try:
            import UnityPy
            from vendor.cls_adapter import load_bundle
        except ImportError:
            raise CliError("缺 UnityPy —— 先跑 python scripts\\deps.py（依赖装在 .pylibs\\）", 1)
        _clsjob.update(running=True, error="", done=0, total=0, stage="定位数据包")
        w = _cls_w_dir()
        if w is None:
            raise CliError("找不到怀旧服数据（…\\mxdclassic\\Maplestory_Classic_Data\\"
                           "StreamingAssets\\aa）—— 工作区选 mxdclassic 或安装根目录", 1)
        cached = _cls_bundle_meta()
        env = None
        bundle = None
        if cached is not None:
            bundle = cached
            _clsjob.update(stage=f"打开 {bundle.name[:20]}…")
            env = load_bundle(bundle, source_dir=w / "w")
            if not any(o.type.name == "MonoBehaviour" and b"miniMap/canvas" in o.get_raw_data()
                       for o in env.objects):
                env = None                        # 缓存的包里没有了（客户端大更新）：重新探测
        if env is None:
            cands = sorted((w / "w").glob("spritesheet_*.bundle"),
                           key=lambda p: p.stat().st_size, reverse=True)
            for i, p in enumerate(cands):
                _clsjob.update(stage=f"探测数据包 {i + 1}/{len(cands)}：{p.name[:20]}…")
                env = load_bundle(p, source_dir=w / "w")
                hit = False
                for o in env.objects:
                    if o.type.name != "MonoBehaviour":
                        continue
                    if b"miniMap/canvas" in o.get_raw_data():
                        hit = True
                        break
                if hit:
                    bundle = p
                    break
                env = None
        if env is None or bundle is None:
            raise CliError("所有 spritesheet 里都找不到 miniMap/canvas —— 客户端结构变了，"
                           "把 aa/w 目录发出来看看", 1)

        # 描述符：MonoBehaviour 里 [0,0,0,W,H,pivX,pivY,0]（W×H 是真实区域）
        _clsjob.update(stage="解析 canvas 描述符")
        desc: dict[str, tuple[int, int]] = {}
        for o in env.objects:
            if o.type.name != "MonoBehaviour":
                continue
            raw = o.get_raw_data()
            if b"miniMap/canvas" not in raw[:400]:
                continue
            ss = re.findall(rb"[\x20-\x7e]{4,}", raw[:160])
            if len(ss) < 4 or not ss[1].startswith(b"Map/Map/Map"):
                continue
            k = (raw.find(b"miniMap/canvas") + 14 + 3) & ~3
            if k + 32 > len(raw):
                continue
            f = struct.unpack("<8f", raw[k:k + 32])
            if f[3] > 1 and f[4] > 1:
                desc[ss[0].decode("utf-8", "replace")] = (int(f[3]), int(f[4]))
        if not desc:
            raise CliError("canvas 描述符解析失败（一个都没解到）", 1)

        _clsjob.update(stage="提取小地图", done=0, total=len(desc))
        if CLS_MMIDX.exists():
            drop_dir(CLS_MMIDX)                  # 旧库整目录进 trash，不逐文件删
        CLS_MMIDX.mkdir(parents=True, exist_ok=True)
        CLS_MASKS.mkdir(parents=True, exist_ok=True)
        index: dict[str, dict] = {}
        for o in env.objects:
            if o.type.name != "Texture2D":
                continue
            t = o.read()
            if not t.m_Name.endswith("_0"):
                continue
            mid = t.m_Name[:-2]
            if mid not in desc:
                continue
            img = np.array(t.image.convert("RGBA"))
            a = img[:, :, 3]
            ys, xs = np.where(a > 0)
            if len(xs) == 0:
                continue
            x0, x1 = int(xs.min()), int(xs.max()) + 1
            y0, y1 = int(ys.min()), int(ys.max()) + 1
            crop = img[y0:y1, x0:x1]
            h, w = crop.shape[:2]
            if w < 8 or h < 8:
                continue
            # RGB 预乘 alpha：透明=黑（atlas 杂色绝不能进库），PNG 仍带透明通道。
            # 找图读图时按 alpha 把这块填回 UI 底色（_cls_canvas_gray），别拿黑底直接比。
            bgra = cv2.cvtColor(crop, cv2.COLOR_RGBA2BGRA)
            al = (bgra[:, :, 3:4].astype(np.float32) / 255.0)
            bgra[:, :, :3] = (bgra[:, :, :3].astype(np.float32) * al).astype(np.uint8)
            cv2.imwrite(str(CLS_MMIDX / f"{mid}.png"), bgra)
            # mask 在建库时一并落盘：导出寻路包/比对地图时直接读二值图，不再扫 PNG。
            cv2.imwrite(str(CLS_MASKS / f"{mid}.png"),
                        np.where(crop[:, :, 3] >= 128, 255, 0).astype(np.uint8))
            index[mid] = {"cw": w, "ch": h, "x0": x0, "y0": y0}
            _clsjob["done"] = len(index)
        if not index:
            raise CliError("一张 canvas 都没提取到 —— 贴图和描述符没对上", 1)
        (CLS_MMIDX / "index.json").write_text(
            json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
        st = bundle.stat()
        (CLS_MMIDX / "index.meta.json").write_text(json.dumps({
            "bundle": str(bundle), "mtime": st.st_mtime, "size": st.st_size,
            "bundle_atime": time.time(), "count": len(index),
            "adapter": _cls_adapter_stamp()}), encoding="utf-8")
        _clsjob["total"] = _clsjob["done"] = len(index)
        _cls_thumbs_build(progress=True)
        _clsjob["stage"] = ""
    except Exception as exc:                    # noqa: BLE001
        _clsjob["error"] = str(exc)
    finally:
        _clsjob["running"] = False
        _cls_lock.release()


def _cls_canvas_gray(mid: str, bg: int = CLS_BG):
    """读一张怀旧服 canvas：按 alpha 把透明区填成游戏里的 UI 底色。

    bundle 里透明区的 RGB 是相邻贴图杂色，建库时预乘 alpha 成了纯黑；
    游戏里这块露的是深灰背景板（≈63）。黑底会让「地形比背景亮」变成
    「地形比背景暗」，明暗极性反转 —— 鳄鱼潭1（地形灰度中位 35）实测
    自匹配从 1.000 掉到 0.189、粗筛排名 509。签名和精排必须共用这一个
    口径，所以两边都走这个函数。"""
    c4 = cv2.imread(str(CLS_MMIDX / f"{mid}.png"), cv2.IMREAD_UNCHANGED)
    if c4 is None:
        return None
    if c4.ndim == 3 and c4.shape[2] == 4:
        bgr = cv2.cvtColor(c4, cv2.COLOR_BGRA2BGR)
        bgr[c4[:, :, 3] < 128] = (bg, bg, bg)
        return cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    return cv2.cvtColor(c4, cv2.COLOR_BGR2GRAY)


def _cls_views(g):
    """canvas → 游戏里可能露出的视口窗口（宽:高≈2:1 的固定高度横条）。

    怀旧服 UIMiniMap 是 ScrollRect：cropY = clamp(py - view_h/2, 0, ch-view_h)，
    视口跟着人物上下滚动，高 canvas 露出的不是永远底部那一截（2026-11-20
    4dc9561 实证）。签名按顶/中/底三个窗口各存一份，粗筛取最像的那份，
    免得「只认底部」把人物在上半张时的正确 canvas 直接踢出候选。
    矮 canvas（h<=vh）三个窗口都退化成整图。"""
    h, w = g.shape
    vh = min(h, max(40, int(round(w / 2))))
    if h <= vh:
        return [g] * CLS_VIEWPORTS
    tops = [0, (h - vh) // 2, h - vh]
    return [g[t:t + vh, :] for t in tops]


def _cls_norm64(g):
    t = cv2.resize(g, (THUMB_PX, THUMB_PX),
                   interpolation=cv2.INTER_AREA).astype(np.float32)
    t -= t.mean()
    std = float(t.std())
    return t / std if std > 1e-3 else t


def _cls_thumb_one(mid: str):
    """一张 canvas → (CLS_VIEWPORTS, 64, 64) 归一化 int8 签名组。"""
    g = _cls_canvas_gray(mid)
    if g is None:
        return None
    return np.stack([np.clip(_cls_norm64(v) * 127.0, -127, 127).astype(np.int8)
                     for v in _cls_views(g)])


def _cls_thumbs_build(progress: bool = False) -> None:
    """怀旧服库的多视口 64×64 归一化签名（500 来张，秒级）。"""
    if cv2 is None or np is None:
        return
    if _cls_thumbs["building"]:
        return
    _cls_thumbs["building"] = True
    try:
        index = json.loads((CLS_MMIDX / "index.json").read_text(encoding="utf-8"))
        mids = sorted(index.keys())
        if progress:
            _clsjob.update(stage="生成找图签名", done=0, total=len(mids))
        rows = [_cls_thumb_one(m) for m in mids]
        arr = np.zeros((len(mids), CLS_VIEWPORTS, THUMB_PX, THUMB_PX), dtype=np.int8)
        kept: list[str] = []
        for mid, t in zip(mids, rows):
            if t is None:
                continue
            arr[len(kept)] = t
            kept.append(mid)
        tmp = CLS_MMIDX / "thumbs.npz.tmp"
        with open(tmp, "wb") as f:
            np.savez_compressed(f, mids=np.array(kept), thumbs=arr[:len(kept)],
                                stamp=np.float64(time.time()),
                                sigver=np.int32(CLS_SIGVER))
        os.replace(tmp, CLS_THUMBS_NPZ)
        if progress:
            _clsjob["done"] = _clsjob["total"]
        _cls_thumbs["state"] = None
    except Exception:                        # noqa: BLE001
        pass
    finally:
        _cls_thumbs["building"] = False


def _cls_thumbs_load():
    """返回 (mids, float32 签名矩阵)；库不在/未建返回 None。"""
    if cv2 is None or np is None:
        return None
    if not _cls_ready():
        return None
    meta = json.loads((CLS_MMIDX / "index.meta.json").read_text(encoding="utf-8"))
    st = _cls_thumbs["state"]
    # 缓存也要认签名版本：只比 bundle mtime 的话，服务不重启而 thumbs.npz
    # 被重建（升了 CLS_SIGVER）时，进程会一直抱着旧口径的签名数组不放。
    if st is not None and st.get("sigver") == CLS_SIGVER \
            and st["bundle_mtime"] == meta.get("mtime"):
        return st["mids"], st["arr"]
    try:
        with np.load(CLS_THUMBS_NPZ, allow_pickle=False) as z:
            ver = int(z.get("sigver", 1))       # 先读版本，别在 np.load 上下文里覆写文件
            if ver == CLS_SIGVER:
                st = {"bundle_mtime": meta.get("mtime"), "sigver": CLS_SIGVER,
                      "mids": z["mids"], "arr": z["thumbs"].astype(np.float32)}
    except Exception:                        # noqa: BLE001
        return None
    if ver != CLS_SIGVER:                     # 换了签名算法：重算（约 1 秒）
        _cls_thumbs_build()
        return _cls_thumbs_load()
    _cls_thumbs["state"] = st
    return st["mids"], st["arr"]


_CLS_SCALES_COARSE = (0.7, 0.85, 1.0, 1.15, 1.3, 1.5)
_CLS_SCALES_FINE = (0.7, 0.74, 0.78, 0.82, 0.86, 0.88, 0.9, 0.92, 0.94,
                    0.95, 0.96, 0.965, 0.98, 1.0, 1.05, 1.1, 1.2, 1.3, 1.5)


def _cls_qcrops(qg, q=None):
    """查询图候选窗口：纯地形画布直接用；整窗/整屏截图按 2:1 滑窗找画布。

    带蓝框的整窗截图先按框线定位 canvas 行，再在行内试几个内缩量——
    蓝框内还有渐变/背板条，直接整行拿来比会把 0.93 压到 0.7。
    宽扁图同样给一组四周内缩候选：游戏里截的小地图窗口往往比 bundle
    canvas 多出几像素渐变条/窗框（怀旧服前置 6 + 底 4）。以前 w/h>1.4
    直接 return [qg]，等于把 chrome 一起压进 64×64 签名，正确图在粗筛
    就被挤掉；多给几个内缩量让粗筛挑最像的一块即可。"""
    h, w = qg.shape
    if w / h > 1.4:
        out = []
        for ym in (0, max(1, round(h * 0.04)), max(1, round(h * 0.08)),
                   max(1, round(h * 0.10)), max(1, round(h * 0.12))):
            for yr in (0, max(1, round(h * 0.04)), max(1, round(h * 0.08))):
                for xm in (0, max(1, round(w * 0.01)), max(1, round(w * 0.02))):
                    y1 = h - yr if yr else h
                    x1 = w - xm if xm else w
                    c = qg[ym:y1, xm:x1]
                    if c.shape[0] >= 8 and c.shape[1] >= 16:
                        out.append(c)
        return out or [qg]
    out = []
    if q is not None and q.ndim == 3:
        # 窗框蓝线 BGR(153,119,85)：相邻两线最大间隔就是 canvas 行
        d = np.max(np.abs(q.astype(np.int16) - np.array([153, 119, 85])), axis=2)
        m = d < 18
        rows = np.where(m.sum(1) >= w * 0.45)[0]
        cols = np.where(m.sum(0) >= h * 0.25)[0]
        if len(rows) >= 4 and len(cols) >= 2:
            gaps = np.diff(rows)
            i = int(np.argmax(gaps))
            if gaps[i] >= 40:
                y0, y1 = int(rows[i]) + 1, int(rows[i + 1])
                x0, x1 = int(cols[0]) + 1, int(cols[-1])
                iw, ih = x1 - x0, y1 - y0
                if ih >= 60 and iw >= 120:
                    seen = set()
                    for xm in (0, round(iw * 0.03), round(iw * 0.05)):
                        for xr in (0, round(iw * 0.03)):
                            for ym in (0, round(ih * 0.07), round(ih * 0.09)):
                                for yr in (0, round(ih * 0.06), round(ih * 0.09)):
                                    key = (y0 + ym, y1 - yr, x0 + xm, x1 - xr)
                                    if key in seen:
                                        continue
                                    seen.add(key)
                                    c = qg[key[0]:key[1], key[2]:key[3]]
                                    if c.shape[0] >= 60 and c.shape[1] >= 120:
                                        out.append(c)
    if out:
        return out
    out = [qg]
    for frac in (0.35, 0.45, 0.55, 0.65):
        ch = int(h * frac)
        if ch < 8:
            continue
        step = max(8, ch // 6)
        for y in range(0, h - ch + 1, step):
            out.append(qg[y:y + ch, :])
    return out


def _cls_match_at(qg, cg, fx, fy):
    """canvas 按 (fx, fy) 缩放后，把查询图当模板在 canvas 里滑窗对齐。

    fx/fy 独立扫：游戏视口是「横向接近 1:1、纵向裁到 ~100px」，以面积比
    推单一等比尺度会刚好跨过最佳点（勇士部落 0.93 → 0.34）。

    只保留「canvas 覆盖查询」这一个方向：查询是游戏里显示出来的那一块，
    必然是完整 canvas 的子区域（视口裁剪 + 镜头滚动）。旧代码在 c2 比查询
    小时反过来 matchTemplate(qg, c2)，等于让 53×21 的窄条在 239×97 上滑
    一万多个位置里挑最像的一块 —— 低信息小 canvas 靠这个稳定刷到 0.4+，
    把必须整图对齐的正确图挤到 200 名开外（鳄鱼潭1 → 被孽咒的丛林）。
    装不下的尺度直接淘汰，交给网格里更大的 fx/fy；也顺带消掉了原来
    「一边大一边小」两个分支都不满足时返回 -1 的夹缝。"""
    qh, qw = qg.shape
    ch, cw = cg.shape
    nw = max(8, int(round(cw * fx)))
    nh = max(8, int(round(ch * fy)))
    if nw < qw or nh < qh:
        return -1.0
    interp = cv2.INTER_AREA if fx < 1 and fy < 1 else cv2.INTER_LINEAR
    try:
        c2 = cv2.resize(cg, (nw, nh), interpolation=interp)
        return float(cv2.matchTemplate(c2, qg, cv2.TM_CCOEFF_NORMED).max())
    except cv2.error:
        return -1.0


def _cls_score_one(qg, cg, qcrops=None, fine=False):
    """查询画布 vs 一张怀旧服 canvas：x/y 独立多尺度，取最高 NCC。

    几乎纯色的 canvas（std<8）直接淘汰，免得常量图在 NCC 里出怪值。
    早期这里用 std<20 挡「低信息窄条把纯色区匹配成 1.0」，但那个误报
    来自小 canvas 当模板满图滑窗；改成只允许查询当模板后，小 canvas
    装不下查询会直接被淘汰，阈值不必那么狠 —— 填了 UI 底色的暗地形图
    （鳄鱼潭1 std≈18.9）会被 20 误杀。"""
    if qg.shape[0] < 8 or qg.shape[1] < 8 or cg.shape[0] < 8 or cg.shape[1] < 8:
        return None
    if float(cg.std()) < 8:
        return None
    qcrops = qcrops or [qg]
    best, bf = -1.0, 1.0
    for crop in qcrops:
        for fx in (_CLS_SCALES_FINE if fine else _CLS_SCALES_COARSE):
            for fy in (_CLS_SCALES_FINE if fine else _CLS_SCALES_COARSE):
                r = _cls_match_at(crop, cg, fx, fy)
                if r > best:
                    best, bf = r, (fx + fy) / 2
    return (best, bf) if best > 0 else None


def _cls_score_aniso(qg, cg, qcrops=None):
    """精排别名：更密的 x/y 独立尺度网格（保留旧调用点语义）。"""
    return _cls_score_one(qg, cg, qcrops, fine=True)


def c_cls_imgsearch(image: str) -> dict:
    """怀旧服截图找图：拿查询图的「地形画布」和 bundle canvas 对齐。

    游戏是固定高度视口 + 镜头跟随人物滚动（ScrollRect），高 canvas 露出的
    横条位置不固定，所以签名库按顶/中/底多视口各存一份、粗筛取最像的那份；
    精排把查询当模板在缩放后的整张 canvas 里滑窗，x/y 独立多尺度对齐。
    整窗/整屏截图自动滑窗找画布区域；库图透明区按 alpha 填成 UI 底色
    （CLS_BG），与游戏显示口径一致。粗筛 → 多尺度粗排 → 前 15 名密网格精排。"""
    if cv2 is None or np is None:
        raise CliError("缺依赖：先跑 python scripts\\deps.py（依赖装在 .pylibs\\ 里）", 1)
    if _cls_w_dir() is None:
        raise CliError("当前工作区找不到怀旧服客户端（mxdclassic 的 Unity 数据包）", 1)
    if not _cls_ready():
        if not _clsjob["running"]:
            threading.Thread(target=_cls_build, daemon=True).start()
        return {"building": True}
    th = _cls_thumbs_load()
    if th is None:                            # 签名还没落盘（正在建）：前端轮询
        return {"building": True}
    mids, arr = th
    raw_b64 = image.split(",", 1)[-1] if image.startswith("data:") else image
    buf = np.frombuffer(base64.b64decode(raw_b64), dtype=np.uint8)
    q = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if q is None:
        raise CliError("图片解析失败 —— 确认粘贴的是截图", 2)
    if q.shape[1] > 560:                      # 整窗截图降采样：面板撑死几百像素宽，
        s = 560.0 / q.shape[1]                # 全窗大图不降的话 matchTemplate 要跑分钟级
        q = cv2.resize(q, (560, max(8, int(round(q.shape[0] * s)))),
                       interpolation=cv2.INTER_AREA)
    # 游戏小地图上叠着 UI 标记（蓝色传送门圈 marks/portal、纯黄玩家点
    # marks/user），库里 canvas 是纯地形。这几个高饱和小色块会被 NCC 当成
    # 结构差异，按颜色掩膜抹掉再用邻域补上。阈值收紧到「纯蓝 / 纯黄」，
    # 避开底部黄绿色草带（R≈150/G≈160/B≈60 不满足）。
    if q.ndim == 3:
        bb, gg, rr = q[:, :, 0], q[:, :, 1], q[:, :, 2]
        mark = (((bb.astype(np.int16) - rr.astype(np.int16)) > 90) & (bb > 150)) \
             | ((rr > 225) & (gg > 210) & (bb < 70))
        nm = int(mark.sum())
        if 0 < nm < q.shape[0] * q.shape[1] * 0.05:
            q = cv2.inpaint(q, mark.astype(np.uint8) * 255, 3, cv2.INPAINT_TELEA)
    qg = cv2.cvtColor(q, cv2.COLOR_BGR2GRAY)
    # 背景归一：贴进来的也可能是库里导出的 PNG（透明区纯黑）或别的截图
    # 工具，底色和 CLS_BG 差太多会把签名/精排口径错开。四角估一个背景
    # 灰度，偏离大时只把「接近背景的像素」平移过去，不动地形。
    corner = np.concatenate((qg[:6, :6].ravel(), qg[:6, -6:].ravel(),
                             qg[-6:, :6].ravel(), qg[-6:, -6:].ravel()))
    qbg = float(np.median(corner))
    if abs(qbg - CLS_BG) > 20:
        m = np.abs(qg.astype(np.int16) - qbg) < 14
        qg = qg.copy()
        qg[m] = np.clip(qg[m].astype(np.int16) + (CLS_BG - qbg), 0, 255).astype(np.uint8)
    qcrops = _cls_qcrops(qg, q)
    qsig = np.stack([_cls_norm64(c).reshape(-1) for c in qcrops])
    qn = float(np.abs(qsig[0]).max())
    if qn < 1e-3:
        raise CliError("截图几乎是纯色（没有可识别的地形），换一张小地图截图", 2)
    # 粗筛：签名库按顶/中/底多视口各存一份，逐窗口打分后按 mid 取最大，
    # 避免「只认底部」把人物在上半张时露出的正确 canvas 踢出 top60。
    if arr.ndim == 4:
        mat = np.max([arr[:, k].reshape(len(mids), -1) @ qsig.T
                      for k in range(arr.shape[1])], axis=0)
    else:                                     # 兼容旧 (n,64,64) 单视口索引
        mat = arr.reshape(len(mids), -1) @ qsig.T
    coarse = mat.max(axis=1)
    crops_of = {str(mids[i]): [int(j) for j in np.argsort(mat[i])[::-1][:5]]
                for i in range(len(mids))}
    cand_mids = [str(mids[i]) for i in np.argsort(coarse)[::-1][:60]]

    def rough(mid: str):
        cg = _cls_canvas_gray(mid)
        if cg is None:
            return None
        crop = qcrops[crops_of[mid][0]]
        r = _cls_score_one(crop, cg, [crop])
        return None if not r else [r[0], r[1], mid]

    with ThreadPoolExecutor(max_workers=8) as ex:
        s1 = [c for c in ex.map(rough, cand_mids) if c]
    s1.sort(reverse=True)
    top15 = [c[2] for c in s1[:15]]

    def refine(mid: str):
        cg = _cls_canvas_gray(mid)
        if cg is None:
            return None
        best = None
        for ci in crops_of[mid][:5]:           # 粗筛只选一个内缩量容易差 0.18，前 5 个都试
            crop = qcrops[ci]
            r = _cls_score_aniso(crop, cg, [crop])
            if r and (best is None or r[0] > best[0]):
                best = r
        r = best
        if not r:
            return None
        for c in s1:                           # 粗排分数保底（aniso 缺网的尺度不至于丢分）
            if c[2] == mid and c[0] > r[0]:
                return [c[0], c[1], mid]
        return [r[0], r[1], mid]

    with ThreadPoolExecutor(max_workers=8) as ex:
        s2 = [c for c in ex.map(refine, top15) if c]
    for c in s1:                              # 没进前 15 的保持粗排分数垫底
        if c[2] not in top15:
            s2.append(c)
    s2.sort(reverse=True)

    index = json.loads((CLS_MMIDX / "index.json").read_text(encoding="utf-8"))
    # 怀旧服 id 有一半左右在现代版数据里也有（同一张图新旧客户端共用 9 位 id，
    # 实测 523 张里 230 张重叠）——这些结果可以直接点开看/导出大地图。
    # 剩下的再按「街道 + 地图名」在现代库里找同名图（新旧版改过 id 的图，21 张）。
    # 两条都不中就是现代版确实没有这张图（改版删掉的旧地图），只能识别 id。
    modern_ids: set[str] = set()
    modern_by_name: dict[tuple[str, str], list[str]] = {}
    try:
        modern_ids = set(c_maps().get("maps") or [])
        mj = MMIDX / "index.json"
        if mj.exists():
            for k, v in json.loads(mj.read_text(encoding="utf-8")).items():
                if not isinstance(v, dict):
                    continue
                k = str(k).zfill(9)
                modern_ids.add(k)
                nm, sd = v.get("name") or "", v.get("street") or ""
                if nm:
                    modern_by_name.setdefault((sd, nm), []).append(k)
    except Exception:                        # noqa: BLE001
        pass
    cls_names = _cls_names()

    def resolve(mid: str):
        """一张 canvas → (open_id, note, mod, alt, 名字元信息)。"""
        nm = cls_names.get(mid.lstrip("0") or "0") or {}
        in_mod = mid.zfill(9) in modern_ids
        alt = ""
        if not in_mod and nm.get("name"):
            cand = modern_by_name.get((nm.get("street") or "", nm["name"])) or []
            if len(set(cand)) == 1:          # 同名唯一才敢认，重名的不猜
                alt = str(cand[0]).zfill(9)
        note = ("现代版有同一张图" if in_mod else
                f"现代版有同名图 {alt}" if alt else
                "现代版数据里没有这张图（只能识别）")
        return (mid.zfill(9) if in_mod else alt), note, in_mod, alt, nm

    # 同一张大地图常被多张 canvas 覆盖：现代版同 id 的和怀旧服独有 id 的往往是
    # 同一张图；「隐秘的研究室」这种还有 24 个 id 共用一张 canvas。按打开目标
    # 或「街道+名字」归并，只留分数最高的一行，并标出同名共几张。
    groups: dict[str, dict] = {}
    order: list[str] = []
    for score, f, mid in s2[:40]:
        open_id, note, in_mod, alt, nm = resolve(mid)
        key = open_id or (f"{nm.get('street')}/{nm.get('name')}" if nm.get("name") else f"id:{mid}")
        if key not in groups:
            groups[key] = {"row": {"id": mid, "score": round(score, 3), "scale": round(f, 2),
                                   "name": nm.get("name") or "", "street": nm.get("street") or "",
                                   "desc": nm.get("desc") or "", "note": note,
                                   "mod": in_mod, "alt": alt, "open": open_id,
                                   "w": index.get(mid, {}).get("cw"),
                                   "h": index.get(mid, {}).get("ch"),
                                   "thumb": f"/preview/minimap-cls/{mid}.png"},
                           "more": 0, "ids": [mid]}
            order.append(key)
        else:
            g = groups[key]
            g["more"] += 1
            g["ids"].append(mid)
            if score > g["row"]["score"]:      # 用分数更高的那行做代表
                g["row"].update({"id": mid, "score": round(score, 3), "scale": round(f, 2),
                                 "w": index.get(mid, {}).get("cw"),
                                 "h": index.get(mid, {}).get("ch"),
                                 "thumb": f"/preview/minimap-cls/{mid}.png"})
    out = []
    for key in order[:9]:
        g = groups[key]
        row = dict(g["row"])
        if g["more"]:
            row["note"] += f"（同图共 {g['more'] + 1} 张）"
        out.append(row)
    # 界面里的百分比是「识别置信度」，不是原始 NCC：游戏截图叠了传送圈、
    # 玩家点、窗沿渐变，和库里的纯 canvas 不可能像素级 1.0。裁掉窗沿后
    # 正确图 NCC 通常到 0.75+，再用 NCC 和第一/第二名的差距折算成置信度，
    # 让「一眼就是这张」显示接近 100%，模棱两可的低分结果仍明显偏低。
    if out:
        leader = out[0]["score"]
        runner = out[1]["score"] if len(out) > 1 else leader - 0.3
        margin = min(1.0, max(0.0, leader - runner) / 0.25)
        for i, row in enumerate(out):
            ncc = row["score"]
            row["raw"] = ncc
            base = (1.0 + math.tanh((ncc - 0.35) / 0.16)) / 2.0
            row["score"] = round(min(0.99, 0.85 * base
                                     + (0.15 * margin if i == 0 else 0.0)), 3)
    return {"building": False, "results": out}


def _web_clsbuild() -> dict:
    """WebUI「怀旧服小地图库」按钮：强制重建（旧库进 trash，后台线程跑）。"""
    if _clsjob["running"]:
        raise CliError("怀旧服小地图库正在构建中", 1)
    if _cls_w_dir() is None:
        raise CliError("当前工作区找不到怀旧服客户端（mxdclassic 的 Unity 数据包）", 1)
    for name in ("index.meta.json", "thumbs.npz"):
        f = CLS_MMIDX / name
        if f.exists():
            f.unlink()
    threading.Thread(target=_cls_build, daemon=True).start()
    return {"started": True}


def c_cls_imgindex() -> dict:
    """怀旧服小地图库状态（找图弹窗轮询用，含构建进度）。"""
    return {**_cls_state(), "done": _clsjob["done"], "total": _clsjob["total"],
            "stage": _clsjob.get("stage", ""), "error": _clsjob["error"]}





# 导出 ----------------------------------------------------------------------

_trash_busy = threading.Event()


def _sweep_trash_now() -> None:
    """同步清空 .cache/trash（rd /s /q 比逐文件删快几十倍；删不掉就重试）。

    供「彻底清除」直接调用——清除不只是挪进 trash，必须把 trash 也删掉才算完。
    """
    trash = CACHE / "trash"
    if not trash.exists():
        return
    _trash_busy.set()
    try:
        for c in list(trash.iterdir()):
            for _ in range(3):          # 被占用/扫描锁拦下就再试，最多 3 轮
                try:
                    if os.name == "nt":
                        subprocess.run(["cmd", "/c", "rd", "/s", "/q", str(c)],
                                       capture_output=True)
                    elif c.is_dir():
                        for f in sorted(c.rglob("*"), key=lambda x: len(x.parts), reverse=True):
                            f.rmdir() if f.is_dir() else f.unlink()
                        c.rmdir()
                    else:
                        c.unlink()
                except BaseException:
                    pass
                if not c.exists():
                    break
        try:
            trash.rmdir()               # 清空后把 trash 目录本身也拿掉
        except BaseException:
            pass
    finally:
        _trash_busy.clear()


def _trash_sweep_async() -> None:
    """后台尽力清空 .cache/trash（常规单目录清理用；清除走 _sweep_trash_now）。"""
    if _trash_busy.is_set():
        return
    threading.Thread(target=_sweep_trash_now, daemon=True).start()


def drop_dir(p: Path) -> None:
    """清空一个导出/缓存目录：**整体改名挪进 .cache/trash/**，秒级完成。

    Windows 上逐文件 rglob+unlink 1.4 万个文件实测只有 19 个/秒（十几分钟），
    还会被环境的批量删除保护拦下——所以必须走目录 rename 这条无损快路，
    真正的删除交给后台线程用系统 rd /s /q 去啃。
    """
    if not p.exists():
        return
    try:
        trash = CACHE / "trash"
        trash.mkdir(parents=True, exist_ok=True)
        p.rename(trash / f"{p.name}-{int(time.time() * 1000)}")
        _trash_sweep_async()
        return
    except BaseException:
        pass
    try:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "rd", "/s", "/q", str(p)], capture_output=True)
    except BaseException:
        pass


def _resolve_mob_link(raw: str, meta: dict) -> str:
    """链接怪（info/link 且自身 0 帧）顺链解析到真正有帧的怪，防环最多 5 跳。"""
    seen: set = set()
    for _ in range(5):
        m = meta.get(raw)
        if not m or m.get("frames", 0) > 0 or not m.get("link") or raw in seen:
            break
        seen.add(raw)
        raw = m["link"]
    return raw


def _ensure_mob_preview(raw: str, ws: Path) -> Path:
    """确保这只怪在 .cache/mob/<raw> 有帧导出，返回目录。"""
    outdir = CACHE / "mob" / raw
    if not outdir.exists() or not any(outdir.rglob("*.png")):
        if outdir.exists():
            drop_dir(outdir)
        outdir.parent.mkdir(parents=True, exist_ok=True)
        _run(["nxmob", "export", str(outdir), "--only", raw, "--named"], _nx_dir(),
             timeout=600)
    return outdir


def _png_feet_oy(p: Path, h: int) -> int:
    """帧 PNG 里最后一个「肉眼可见」行（该行存在 alpha>=100 的像素）的行号+1。

    幽灵/烟雾类怪（幽灵白雪人等）的底部是一段渐隐尾巴：alpha 从 255 一路掉到
    17~85，贴图确实贴着 canvas 底，但深色背景上那段尾巴完全看不见——按 canvas
    底对齐就会显得整只怪浮空。按可见底部做竖直锚点，普通怪（脚踩实线）结果
    不变，幽灵怪的可见身体才踩在地面上。打不开图就退回 canvas 高度。
    """
    try:
        from PIL import Image
        with Image.open(p) as im:
            if im.mode != "RGBA":
                im = im.convert("RGBA")
            w, ih = im.size
            if ih != h:
                return h                       # manifest 和图对不上，别瞎修
            data = im.tobytes()                # RGBA 行主序
        step = w * 4
        for y in range(ih - 1, -1, -1):
            row = data[y * step:(y + 1) * step]
            for i in range(3, step, 4):
                if row[i] >= 100:
                    return y + 1
    except Exception:
        pass
    return h


def _mob_anchor(w: int, h: int, ox: int, oy: int,
                path: "Path | None" = None) -> tuple[int, int]:
    """怪物帧锚点兜底：国服 Mob.nx 的帧节点下没有 origin 属性，nxmob 写出的
    manifest 全是 (0,0)——那是「贴图左上角」而不是锚点，会把怪摆到地面右下方。
    没有真锚点时按怪物通用规则取脚底中心；竖直方向尽量用 _png_feet_oy 的
    「可见底部」而不是 canvas 底（幽灵怪的渐隐尾巴在深色背景上看不见）。"""
    if ox == 0 and oy == 0:
        return w // 2, (_png_feet_oy(path, h) if path else h)
    return ox, oy


_ANIM_MEMO: OrderedDict = OrderedDict()


def _mob_anim_frames(ws: Path, kind_id: str, cls: bool = False) -> dict:
    """一种怪的全部动画帧，按动作分组：{action: [(path, w, h, ox, oy), ...]}。

    每帧 PNG 都按自己的包围盒裁出，ox/oy 是该帧锚点（脚底基准）；
    stand/move/attack1/hit1/die1/jump/fly 等动作都在 manifest 里。没图返回 {}。
    结果 LRU memo（YOLO 批量合成每个窗口每种怪都来查一遍，rglob+CSV 解析
    一张图要重复上百次，2026-11-17 实测是导出最大热点之一）。"""
    key = (str(ws), str(kind_id), bool(cls))
    with _MEMO_LOCK:
        hit = _ANIM_MEMO.get(key)
        if hit is not None:
            _ANIM_MEMO.move_to_end(key)
            return hit
    raw = kind_id.lstrip("0") or "0"
    if cls:
        try:
            d = c_cls_asset_detail("mob", "all", raw)
        except CliError:
            return {}
        anims: dict[str, list] = {}
        for fr in d.get("frames") or []:
            img_key = str(fr.get("img_key") or fr.get("key") or "")
            try:
                p = _cls_frame_disk_hit(img_key) or c_cls_frame_png(img_key)
            except CliError:
                continue
            if not p:
                continue
            anims.setdefault(str(fr.get("anim") or "stand"), []).append(
                (Path(p), int(fr.get("w") or 0), int(fr.get("h") or 0),
                 int(fr.get("ox") or 0), int(fr.get("oy") or 0)))
        anims = _strip_noise_anims(anims)
        with _MEMO_LOCK:
            _ANIM_MEMO[key] = anims
            while len(_ANIM_MEMO) > 512:
                _ANIM_MEMO.popitem(last=False)
        return anims
    mobnx = _nx_dir() / "Mob.nx"
    if mobnx.exists():
        meta = {m["id"]: m for m in mob_meta(mobnx)}
        raw = _resolve_mob_link(raw, meta)
        # nxmob 的 --only 只认 WZ 里的原始 id（带前导 0），meta 里存了原始值
        raw = (meta.get(raw) or {}).get("raw") or raw.zfill(7)
    else:
        raw = raw.zfill(7)
    try:
        outdir = _ensure_mob_preview(raw, ws)
    except Exception:
        return {}
    by_name = {p.name: p for p in outdir.rglob("*.png")}
    anims: dict[str, list] = {}
    man = outdir / "manifest.csv"
    if man.exists():
        try:
            man_text = man.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:      # 个别历史 manifest 带 GBK 字节：宽松解码
            man_text = man.read_bytes().decode("utf-8", errors="replace")
        for f in list(csv.reader(man_text.splitlines()))[1:]:
            if len(f) < 10 or f[4] not in by_name:
                continue
            try:
                w, h, ox, oy = (int(x) for x in f[5:9])
            except ValueError:
                continue
            ox, oy = _mob_anchor(w, h, ox, oy, by_name[f[4]])
            anims.setdefault(f[2], []).append((by_name[f[4]], w, h, ox, oy))
    if not anims and by_name:          # 兜底：没有 manifest 就按文件名前缀分组
        from PIL import Image
        for name, p in sorted(by_name.items()):
            with Image.open(p) as im:
                w, h = im.size
            anims.setdefault(name.split("_")[0], []).append((p, w, h, w // 2, _png_feet_oy(p, h)))
    anims = _strip_noise_anims(anims)
    with _MEMO_LOCK:
        _ANIM_MEMO[key] = anims
        while len(_ANIM_MEMO) > 512:
            _ANIM_MEMO.popitem(last=False)
    return anims


# 各动作的抽取权重：站/走/飞最常见，攻击次之，受击/死亡/跳跃偏少
ACT_WEIGHTS = (("stand", 3), ("move", 3), ("walk", 3), ("fly", 3),
               ("attack", 2), ("regen", 2),
               ("hit", 1), ("die", 1), ("jump", 1))


def _act_weight(act: str) -> float:
    for pre, w in ACT_WEIGHTS:
        if act.startswith(pre):
            return float(w)
    return 1.0


def c_mob_icon(raw: str) -> dict:
    """一只怪的「立绘」：stand 帧给地图叠加用；anims 给多种动作状态用。

    anims = {动作名: [{url,w,h,ox,oy} 每帧]}——站/走/攻击/受击/死亡等全动作帧表，
    页面叠加随机挑状态，和导出合成（_composite_mobs）同款规则。
    """
    ws = _need_ws()
    if not re.fullmatch(r"\d+", raw):
        raise CliError("怪 id 不合法（应为数字）", 2)
    anims_raw = _mob_anim_frames(ws, raw)
    if not anims_raw:
        raise CliError("这只怪没有图片资源", 1)
    anims = {act: [{"url": f"/preview/{p.relative_to(CACHE).as_posix()}",
                    "w": w, "h": h, "ox": ox, "oy": oy}
                   for p, w, h, ox, oy in frs]
             for act, frs in anims_raw.items()}
    pick, w, h, ox, oy = (anims_raw.get("stand") or
                          next(iter(anims_raw.values())))[0]
    return {"path": str(pick),
            "url": f"/preview/{pick.relative_to(CACHE).as_posix()}",
            "w": w, "h": h, "ox": ox, "oy": oy,
            "anims": anims}


_NPC_ANIM_MEMO: OrderedDict = OrderedDict()


def _ensure_npc_preview(raw: str) -> Path:
    outdir = CACHE / "npc" / raw
    if not outdir.exists() or not any(outdir.rglob("*.png")):
        if outdir.exists():
            drop_dir(outdir)
        outdir.parent.mkdir(parents=True, exist_ok=True)
        _run(["nxnpc", "export", str(outdir), "--only", raw], _nx_dir(),
             timeout=600)
    return outdir


def _npc_anim_frames(kind_id: str) -> dict:
    key = str(kind_id)
    with _MEMO_LOCK:
        hit = _NPC_ANIM_MEMO.get(key)
        if hit is not None:
            _NPC_ANIM_MEMO.move_to_end(key)
            return hit
    raw = key.lstrip("0") or "0"
    raw = raw.zfill(7)
    try:
        outdir = _ensure_npc_preview(raw)
    except Exception:
        return {}
    by_name = {p.name: p for p in outdir.rglob("*.png")}
    anims: dict[str, list] = {}
    man = outdir / "manifest.csv"
    if man.exists():
        for row in list(csv.reader(man.read_text(encoding="utf-8-sig").splitlines()))[1:]:
            if len(row) < 10 or row[4] not in by_name:
                continue
            try:
                w, h, ox, oy = (int(x) for x in row[5:9])
            except ValueError:
                continue
            ox, oy = _mob_anchor(w, h, ox, oy, by_name[row[4]])
            anims.setdefault(row[2], []).append((by_name[row[4]], w, h, ox, oy))
    if not anims:
        return {}
    with _MEMO_LOCK:
        _NPC_ANIM_MEMO[key] = anims
        while len(_NPC_ANIM_MEMO) > 256:
            _NPC_ANIM_MEMO.popitem(last=False)
    return anims


_CLS_BUNDLE_TEX: dict[str, object] = {}
_CLS_BUNDLE_TEX_LOCK = threading.RLock()


def _cls_npc_frame(w: Path, entry: dict):
    with _CLS_BUNDLE_TEX_LOCK:
        key = str(w)
        if key not in _CLS_BUNDLE_TEX:
            from vendor.clsmap import BundleTex
            _CLS_BUNDLE_TEX[key] = BundleTex(w)
        return _CLS_BUNDLE_TEX[key].frame(entry)


def c_npc_icon(raw: str, cls: bool = False) -> dict:
    raw = str(raw).strip().lstrip("0") or "0"
    if cls:
        w = _cls_w_dir()
        if w is None:
            raise CliError("找不到怀旧服数据", 1)
        reg = _wzjs_registry(w)
        candidates = (raw.zfill(7), raw.zfill(8), raw)
        keys = []
        for cid in candidates:
            keys = [k for k in reg if k.startswith(f"Npc/{cid}/")]
            if keys:
                break
        if not keys:
            raise CliError("这个 NPC 没有图片资源", 1)
        action_order = ("stand", "stand1", "stand2")
        actions = sorted({k.split("/")[2] for k in keys})
        action = next((a for a in action_order if a in actions), actions[0])
        frames = sorted((k for k in keys if k.split("/")[2] == action),
                        key=lambda k: int(k.rsplit("/", 1)[-1]))
        entry = reg[frames[0]]
        png = CACHE / "wzjs-npc" / f"{raw}.png"
        png.parent.mkdir(parents=True, exist_ok=True)
        if not png.is_file():
            with _CLS_BUNDLE_TEX_LOCK:
                if not png.is_file():
                    im = _cls_npc_frame(w, entry)
                    if im is None:
                        raise CliError("这个 NPC 的图片资源读取失败", 1)
                    im.save(png)
        ox = round(entry["w"] * float(entry.get("px") or 0))
        oy = round(entry["h"] * (1 - float(entry.get("py") or 0)))
        return {"url": f"/preview/{png.relative_to(CACHE).as_posix()}",
                "w": entry["w"], "h": entry["h"], "ox": ox, "oy": oy,
                "action": action}
    anims_raw = _npc_anim_frames(raw)
    if not anims_raw:
        raise CliError("这个 NPC 没有图片资源（现代库需要转换 Npc.wz）", 1)
    pick, w, h, ox, oy = (anims_raw.get("stand") or
                          next(iter(anims_raw.values())))[0]
    return {"url": f"/preview/{pick.relative_to(CACHE).as_posix()}",
            "w": w, "h": h, "ox": ox, "oy": oy,
            "action": "stand"}


def _read_manifest(outdir: Path, root: Path, url_prefix: str, pngs: list[Path]) -> list[dict]:
    """把 nxmob 的 manifest.csv 解析成帧表（含 origin/锚点/延迟）。

    每帧 PNG 都按自己的包围盒裁出来（28x28、31x28…），画面位置由 ox/oy 决定。
    """
    man = outdir / "manifest.csv"
    if not man.exists():
        return []
    by_name: dict[str, Path] = {}
    for p in pngs:
        by_name.setdefault(p.name, p)
    out: list[dict] = []
    rows = list(csv.reader(man.read_text(encoding="utf-8-sig").splitlines()))
    for f in rows[1:]:
        if len(f) < 10:
            continue
        p = by_name.get(f[4])
        if p is None:
            continue
        try:
            w, h, ox, oy, delay = (int(x) for x in f[5:10])
        except ValueError:
            continue
        ox, oy = _mob_anchor(w, h, ox, oy, p)
        out.append({"file": f[4],
                    "path": str(p),
                    "url": url_prefix + p.relative_to(root).as_posix(),
                    "anim": f[2], "frame": int(f[3]),
                    "w": w, "h": h, "ox": ox, "oy": oy, "delay": delay})
    # 素材页展示列表同样剔除加密噪点帧（源文件保留，只是不上台面）
    return [r for r in out if not _is_noise(Path(r["path"]))]


def c_mob_export(raw: str, preview: bool = False) -> dict:
    """导出一只怪的全部动画帧 PNG（逐帧，含锚点 manifest）。

    preview=True 只出预览（.cache，重复调用秒回）；默认导出到 .exports/mobs/。
    链接怪（info/link）自动顺链导出目标怪。
    """
    ws = _need_ws()
    raw = str(raw).strip()
    if not re.fullmatch(r"\d+", raw):
        raise CliError("怪 id 不合法（应为数字）", 2)
    raw_req = raw
    mobnx = _nx_dir() / "Mob.nx"
    if mobnx.exists():
        meta = {m["id"]: m for m in mob_meta(mobnx)}
        raw = _resolve_mob_link(raw, meta)
        raw = (meta.get(raw) or {}).get("raw") or raw.zfill(7)
    link_info = {"from": raw_req, "to": raw} if raw != raw_req else None
    if preview:
        outdir = _ensure_mob_preview(raw, ws)
    else:
        outdir = EXPORTS / "mobs" / raw
        if outdir.exists():
            drop_dir(outdir)
        outdir.parent.mkdir(parents=True, exist_ok=True)
        _run(["nxmob", "export", str(outdir), "--only", raw, "--named"], _nx_dir(),
             timeout=600)
    pngs = sorted(outdir.rglob("*.png"))
    if not pngs:
        raise CliError("没导出任何帧（这只怪可能没有图片资源）", 1)
    root = CACHE if preview else EXPORTS
    prefix = "/preview/" if preview else "/exports/"
    good = [p for p in pngs if not _is_noise(p)]
    if not good:
        raise CliError("这只怪的帧全是加密噪点（国服运行时解密，无法还原）", 1)
    return {"dir": str(outdir), "count": len(good),
            "pngs": [prefix + p.relative_to(root).as_posix() for p in good[:400]],
            "png_paths": [str(p) for p in good],
            "frames": _read_manifest(outdir, root, prefix, pngs),
            "preview": preview, "link": link_info}


def _pet_nx() -> Path:
    nx = _nx_dir() / "Pet.nx"
    if not nx.is_file():
        raise CliError("缺少 Pet.nx：先运行 wztool convert Pet.nx"
                       "（国服数据源会自动从 Item/Pet 转换）", 1)
    return nx


def c_pet_list() -> dict:
    """列出全部宠物（id / 名字 / 动画数 / 帧数），数据来自 Pet.nx。"""
    _pet_nx()
    text = _run(["nxpet", "list"], _nx_dir(), timeout=600)
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        try:
            rows.append({"id": r["id"], "name": r["name"],
                         "anims": int(r["anims"]), "frames": int(r["frames"])})
        except (KeyError, TypeError, ValueError):
            continue
    return {"count": len(rows), "pets": rows}


def c_pet_export(only: str = "", icons_only: bool = False, no_icons: bool = False,
                 stand_only: bool = False, first_frame: bool = False,
                 flat: bool = False, named: bool = True) -> dict:
    """导出宠物图：默认全部宠物、全部动作和图标 → .exports/pets/。

    only 给定时只导出一只到 .exports/pets/<id>/，其余参数用于缩小范围。
    manifest.csv 列: id,name,anim,frame,file,w,h,ox,oy,delay。
    """
    _pet_nx()
    only = str(only or "").strip()
    if only and not re.fullmatch(r"\d+", only):
        raise CliError("宠物 id 不合法（应为数字）", 2)
    outdir = EXPORTS / "pets" / only if only else EXPORTS / "pets"
    if outdir.exists():
        drop_dir(outdir)
    outdir.parent.mkdir(parents=True, exist_ok=True)
    args = ["nxpet", "export", str(outdir)]
    if only:
        args += ["--only", only]
    if icons_only:
        args += ["--icons-only"]
    if no_icons:
        args += ["--no-icons"]
    if stand_only:
        args += ["--stand-only"]
    if first_frame:
        args += ["--first-frame"]
    if flat:
        args += ["--flat"]
    if named:
        args += ["--named"]
    log = _run(args, _nx_dir(), timeout=21600)
    pngs = sorted(outdir.rglob("*.png"))
    if not pngs:
        raise CliError("没有导出任何宠物图（Pet.nx 可能未转换或损坏）", 1)
    prefix = "/exports/"
    return {"dir": str(outdir), "count": len(pngs),
            "pngs": [prefix + p.relative_to(EXPORTS).as_posix() for p in pngs[:400]],
            "frames": _read_pet_manifest(outdir, EXPORTS, prefix, pngs) if only else [],
            "log_tail": log.strip().splitlines()[-4:]}

def _read_pet_manifest(outdir: Path, root: Path, url_prefix: str,
                       pngs: list[Path]) -> list[dict]:
    """解析宠物 manifest；info/icon* 的 frame 是名称，其他动作是数字。"""
    man = outdir / "manifest.csv"
    if not man.exists():
        return []
    try:
        man_text = man.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        man_text = man.read_bytes().decode("utf-8", errors="replace")
    by_name = {p.name: p for p in pngs}
    out: list[dict] = []
    for f in csv.reader(man_text.splitlines()):
        if len(f) < 10 or f[0] == "id":
            continue
        p = by_name.get(f[4])
        if p is None:
            continue
        try:
            w, h, ox, oy, delay = (int(x) for x in f[5:10])
        except ValueError:
            continue
        frame = int(f[3]) if f[3].isdigit() else f[3]
        out.append({"file": f[4], "path": str(p),
                    "url": url_prefix + p.relative_to(root).as_posix(),
                    "anim": f[2], "frame": frame,
                    "w": w, "h": h, "ox": ox, "oy": oy, "delay": delay})
    return out

def c_pet_frames(only: str) -> dict:
    """只读已导出的宠物帧，供 WebUI 预览。

    支持整库导出 .exports/pets/<id>_<name>/ 和单只导出
    .exports/pets/<id>/ 两种目录结构。不会重新导出或删除任何文件。
    """
    only = str(only or "").strip()
    if not re.fullmatch(r"\d+", only):
        raise CliError("宠物 id 不合法（应为数字）", 2)

    pets_dir = EXPORTS / "pets"
    full_manifest = pets_dir / "manifest.csv"
    single_manifest = pets_dir / only / "manifest.csv"
    manifests: list[Path] = [m for m in (full_manifest, single_manifest) if m.is_file()]

    def read_rows(man: Path) -> list[list[str]]:
        try:
            text = man.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            text = man.read_bytes().decode("utf-8", errors="replace")
        return [r for r in csv.reader(text.splitlines())
                if len(r) >= 10 and r[0] == only]

    rows: list[list[str]] = []
    manifest_used: Path | None = None
    # 整库清单优先：若全库目录和旧的单只目录同时存在，预览只取全库那一份。
    if full_manifest in manifests:
        rows = read_rows(full_manifest)
        if rows:
            manifest_used = full_manifest
    if not rows and single_manifest in manifests:
        rows = read_rows(single_manifest)
        if rows:
            manifest_used = single_manifest
    if not rows or manifest_used is None:
        raise CliError("该宠物尚未导出。请先点「导出选中」或「导出全部宠物」。", 1)

    name = rows[0][1] or ""
    bases: list[Path] = []
    if manifest_used == full_manifest:
        try:
            bases.extend(d for d in sorted(pets_dir.iterdir())
                         if d.is_dir() and d.name.startswith(only + "_"))
        except OSError:
            pass
    else:
        single_root = pets_dir / only
        bases.append(single_root)
        try:
            bases.extend(d for d in sorted(single_root.iterdir())
                         if d.is_dir() and d.name.startswith(only + "_"))
        except OSError:
            pass

    # 小范围建立 basename 索引，最多只扫描一只宠物的目录。
    by_name: dict[str, Path] = {}
    for base in bases:
        if not base.is_dir():
            continue
        try:
            for png in base.rglob("*.png"):
                by_name.setdefault(png.name, png)
        except OSError:
            continue

    frames: list[dict] = []
    for f in rows:
        raw_file = f[4].replace("\\", "/")
        png: Path | None = None
        for base in bases:
            direct = base / raw_file
            if direct.is_file():
                png = direct
                break
        if png is None:
            png = by_name.get(Path(raw_file).name)
        if png is None:
            continue
        try:
            w, h, ox, oy, delay = (int(x) for x in f[5:10])
        except ValueError:
            continue
        try:
            url = "/exports/" + png.relative_to(EXPORTS).as_posix()
        except ValueError:
            continue
        frame = int(f[3]) if f[3].isdigit() else f[3]
        frames.append({"file": f[4], "path": str(png), "url": url,
                       "anim": f[2], "frame": frame,
                       "w": w, "h": h, "ox": ox, "oy": oy, "delay": delay})

    if not frames:
        raise CliError("导出清单存在，但 PNG 文件缺失。请重新导出选中宠物。", 1)
    return {"id": only, "name": name, "count": len(frames), "frames": frames}


def _mob_feature_vector(im) -> "np.ndarray | None":
    from PIL import Image
    """一张怪物帧算成一个定长特征向量（HOG 形状 + 4×4×4 颜色直方图）。

    这里先做的是“轻量特征库”，不是训练模型：每只怪只需要一张标准帧。
    特征已经归一化，之后可以直接用余弦相似度做最近邻匹配。
    """
    if cv2 is None or np is None:
        raise CliError("怪物特征导出需要 opencv-python-headless / numpy", 1)
    if im.width <= 0 or im.height <= 0:
        return None
    bbox = im.getbbox()
    if bbox:
        im = im.crop(bbox)
        if im.width <= 0 or im.height <= 0:
            return None
    size = 64
    scale = min(size / im.width, size / im.height)
    nw, nh = max(1, round(im.width * scale)), max(1, round(im.height * scale))
    im = im.resize((nw, nh))
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.alpha_composite(im, ((size - nw) // 2, (size - nh) // 2))
    arr = np.asarray(canvas)
    alpha = arr[:, :, 3]
    bgr = cv2.cvtColor(arr[:, :, :3], cv2.COLOR_RGB2BGR)
    bgr[alpha < 16] = 0
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    hog = cv2.HOGDescriptor((size, size), (16, 16), (8, 8), (8, 8), 9)
    shape = hog.compute(gray).reshape(-1).astype(np.float32)
    mask = (alpha >= 16).astype(np.uint8)
    color = cv2.calcHist([bgr], [0, 1, 2], mask, [4, 4, 4],
                         [0, 256, 0, 256, 0, 256]).reshape(-1).astype(np.float32)
    color_sum = float(color.sum())
    if color_sum > 0:
        color /= color_sum
    vec = np.concatenate([shape, color])
    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec /= norm
    return vec.astype(np.float32)


def c_mob_features() -> dict:
    from PIL import Image
    """全库怪物特征导出：每只怪 × 每个动作 × 全部帧，正向 + 镜像各算一个向量。

    输出 .exports/mob_features/：features.npy + metadata.jsonl + manifest.json。
    metadata.jsonl 的 index 对应 features.npy 的行号，按行做最近邻即可。
    """
    ws = _need_ws()
    mobs = c_mobs()["mobs"]
    outdir = EXPORTS / "mob_features"
    drop_dir(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    vectors: list[np.ndarray] = []
    for m in mobs:
        if not m.get("img_ok"):
            _feat_progress(m)
            continue
        anims = _mob_anim_frames(ws, m["id"])
        if not anims:
            continue
        for action, frs in anims.items():
            for fi, (path, w, h, ox, oy) in enumerate(frs):
                try:
                    im = Image.open(path).convert("RGBA")
                except Exception:
                    continue
                for flip in (False, True):
                    used = im.transpose(Image.FLIP_LEFT_RIGHT) if flip else im
                    vec = _mob_feature_vector(used)
                    if vec is None:
                        continue
                    rows.append({
                        "index": len(vectors),
                        "mob_id": m["id"],
                        "raw": m["raw"],
                        "name": m.get("name") or "",
                        "action": action,
                        "frame": fi,
                        "flip": flip,
                        "w": w, "h": h, "ox": ox, "oy": oy,
                        "path": str(path),
                        "boss": int(m.get("boss") or 0),
                        "level": int(m.get("level") or 0),
                        "tier": m.get("tier") or "normal",
                    })
                    vectors.append(vec)
        _feat_progress(m)
    if not vectors:
        raise CliError("没有可导出特征的怪物帧（Mob.nx 没转换？）", 1)
    mat = np.stack(vectors).astype(np.float32)
    np.save(outdir / "features.npy", mat, allow_pickle=False)
    with (outdir / "metadata.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    (outdir / "manifest.json").write_text(json.dumps({
        "version": 2,
        "method": "hog64+colorhist4x4x4",
        "dim": int(mat.shape[1]),
        "vectors": int(mat.shape[0]),
        "mobs": len({r["mob_id"] for r in rows}),
        "path": str(outdir),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"dir": str(outdir), "dim": int(mat.shape[1]),
            "vectors": int(mat.shape[0]), "mobs": len({r["mob_id"] for r in rows})}


# WebUI 特征导出后台任务：按钮点击立即返回，前端轮询 /api/progress 的 feat 段
_featjob = {"running": False, "done": 0, "total": 0, "stage": "",
            "error": "", "result": None}
_FEAT_LOCK = threading.Lock()


def _feat_progress(m: dict) -> None:
    with _FEAT_LOCK:
        _featjob["done"] += 1
        _featjob["stage"] = f"怪物 {m.get('name') or m['id']}"


def _feat_run() -> None:
    try:
        d = c_mob_features()
        with _FEAT_LOCK:
            _featjob["result"] = d
    except Exception as e:                     # noqa: BLE001
        with _FEAT_LOCK:
            _featjob["error"] = str(e)
    finally:
        with _FEAT_LOCK:
            _featjob["running"] = False


def c_mob_features_start() -> dict:
    with _FEAT_LOCK:
        if _featjob["running"]:
            return {"started": True, "already": True,
                    "done": _featjob["done"], "total": _featjob["total"]}
        mobs = c_mobs()["mobs"]
        _featjob.update(running=True, done=0, total=len(mobs), stage="",
                        error="", result=None)
    threading.Thread(target=_feat_run, daemon=True).start()
    return {"started": True, "total": len(mobs)}


# ---------------------------------------------------------------- 人物素材（角色）

#: 部位 -> Character.nx 里的目录名。skin（肤色）比较特殊：身体 000020XX / 头 000120XX
CHAR_CATS = {
    "skin": "Skin", "hair": "Hair", "face": "Face", "cap": "Cap",
    "coat": "Coat", "pants": "Pants", "longcoat": "Longcoat", "shoes": "Shoes",
    "glove": "Glove", "cape": "Cape", "shield": "Shield", "weapon": "Weapon",
}
CHAR_SLOTS = ("hair", "face", "cap", "coat", "pants", "longcoat",
              "shoes", "glove", "cape", "shield", "weapon")

#: 客户端 Body.cpp 里的肤色名（String.nx 里没有 Skin 段）
CHAR_SKINS = ["Light", "Tan", "Dark", "Pale", "Ashen", "Green", "", "", "",
              "Ghostly", "Pale Pink", "Clay", "Alabaster"]

#: 图层顺序：客户端权威 zmap（国服 Base.wz 的 zmap_cn.img 数值序，zmap.img
#: 并集补齐变体名，184 项，2026-11-09 提取）。zmap 数值越小越在顶层
#: （face 40 < head 43 → 脸画在头盖骨上面；capAccessoryBelowBody 77 >
#: body 74 → 假发帽脑后块藏在身体后面），表已按绘制序排好（底→顶）。
#: 此前手抄的 40 项映射漏了 36 个 z 名——假发帽的 capAccessoryBelowBody
#: 落进兜底 50 盖住脸，是「人物没有人脸」bug 的根因。
CHAR_ZMAP_ORDER = (
    'backSaddleFront', 'saddleMid', 'backWeaponEffectUnder', 'Bd', 'Hd', 'backWeaponEffectOver',
    'Hr', 'Fc', 'At', 'Af', 'Am', 'Ae',
    'As', 'Ay', 'Cp', 'Ri', 'backWeaponOverGloveEffectUnder', 'Gv',
    'Wp', 'backWeaponOverGloveEffectOver', 'Si', 'So', 'Pn', 'Ws',
    'Ma', 'Wg', 'Sr', 'Tm', 'Sd', 'backTamingMobMid',
    'backMobEquipUnderSaddle', 'backSaddle', 'backAccessoryOverHead', 'backMobEquipMid', 'backTamingMobFront', 'backMobEquipFront',
    'mobEquipRear', 'tamingMobRear', 'backWeaponOverHeadEffectUnder', 'saddleRear', 'characterEnd', 'backWeaponOverHeadEffectOver',
    'backWeapon', 'backHairBelowHead', 'backShieldBelowBody', 'backMailChestAccessory', 'backCapAccessory', 'backWeaponOverShieldEffectUnder',
    'backAccessoryFace', 'backAccessoryEar', 'backWeaponOverShieldEffectOver', 'backBody', 'backGlove', 'backGloveWrist',
    'weaponBelowBodyEffectUnder', 'backWeaponOverGlove', 'backMailChestBelowPants', 'weaponBelowBodyEffectOver', 'backPantsBelowShoes', 'backShoesBelowPants',
    'backPants', 'backShoes', 'backPantsOverShoesBelowMailChest', 'backMailChest', 'backPantsOverMailChest', 'backMailChestOverPants',
    'backHead', 'backAccessoryFaceOverHead', 'backCape', 'backHairBelowCap', 'backHairBelowCapNarrow', 'backHairBelowCapWide',
    'backWeaponOverHead', 'backCap', 'backHair', 'backCapOverHair', 'backShield', 'backWeaponOverShield',
    'backWing', 'backHairOverCape', 'capeBelowWeapon', 'weaponBelowBody', 'weaponOverBodyEffectUnder', 'hairBelowBody',
    'capeBelowBody', 'weaponOverBodyEffectOver', 'shieldBelowBody', 'capAccessoryBelowBody', 'gloveBelowBody', 'gloveWristBelowBody',
    'body', 'gloveOverBody', 'mailChestBelowPants', 'weaponOverArmBelowHeadEffectUnder', 'pantsBelowShoes', 'shoes',
    'weaponOverArmBelowHeadEffectOver', 'pants', 'mailChestOverPants', 'weaponEffectUnder', 'shoesOverPants', 'pantsOverShoesBelowMailChest',
    'weaponEffectOver', 'shoesTop', 'mailChest', 'pantsOverMailChest', 'mailChestOverHighest', 'gloveWristOverBody',
    'mailChestTop', 'weaponOverBody', 'armBelowHead', 'mailArmBelowHead', 'armBelowHeadOverMailChest', 'accessoryEyeBelowFace',
    'gloveBelowHead', 'mailArmBelowHeadOverMailChest', 'gloveWristBelowHead', 'weaponOverArmBelowHead', 'shield', 'weapon',
    'arm', 'hand', 'glove', 'capeOverFace', 'mailArm', 'gloveWrist',
    'cape', 'head', 'hairShade', 'accessoryFaceBelowFace', 'accessoryOverHair', 'face',
    'accessoryEarOverHair', 'accessoryFaceOverFaceBelowCap', 'capBelowAccessory', 'accessoryEar', 'weaponBelowArmEffectUnder', 'capAccessoryBelowAccFace',
    'accessoryFace', 'weaponBelowArmEffectOver', 'accessoryEyeShadow', 'accessoryEye', 'hair', 'cap',
    'capAccessory', 'accessoryEyeOverCap', 'capeOverArm', 'hairOverHead', 'capOverHair', 'weaponOverArmEffectUnder',
    'weaponBelowArm', 'armOverHairBelowWeapon', 'weaponOverArmEffectOver', 'mailArmOverHairBelowWeapon', 'armOverHair', 'gloveBelowMailArm',
    'mailArmOverHair', 'gloveWristBelowMailArm', 'weaponOverHandEffectUnder', 'weaponOverArm', 'handBelowWeapon', 'weaponOverHandEffectOver',
    'gloveBelowWeapon', 'gloveWristBelowWeapon', 'shieldOverHair', 'weaponOverHand', 'weaponOverGloveEffectUnder', 'handOverHair',
    'gloveOverHair', 'weaponOverGloveEffectOver', 'gloveWristOverHair', 'weaponOverGlove', 'weaponWristOverGloveEffectUnder', 'capeOverHead',
    'weaponWristOverGlove', 'weaponWristOverGloveEffectOver', 'emotionOverBody', 'characterStart', 'tamingMobMid', 'mobEquipUnderSaddle',
    'saddleFront', 'mobEquipMid', 'tamingMobFront', 'mobEquipFront',
)
CHAR_ZRANK = {name: i for i, name in enumerate(CHAR_ZMAP_ORDER)}
CHAR_ZSLOT = {"body": CHAR_ZRANK["body"], "head": CHAR_ZRANK["head"],
              "hair": CHAR_ZRANK["hair"], "face": CHAR_ZRANK["face"],
              "cap": CHAR_ZRANK["cap"], "coat": CHAR_ZRANK["mailChest"],
              "longcoat": CHAR_ZRANK["mailChest"], "pants": CHAR_ZRANK["pants"],
              "shoes": CHAR_ZRANK["shoes"], "glove": CHAR_ZRANK["glove"],
              "cape": CHAR_ZRANK["cape"], "shield": CHAR_ZRANK["shield"],
              "weapon": CHAR_ZRANK["weapon"]}

_char_cache: dict = {"lists": {}}


def _char_nx() -> Path:
    ch = _nx_dir() / "Character.nx"
    if not ch.exists():
        hint = "国服数据源还没转换 Character.nx（工作区卡片点「转换」会一起生成）" \
            if _cn_mode() is not None else "先转换 Character.wz"
        raise CliError(f"没有 Character.nx —— {hint}", 1)
    return ch


def c_char_parts(cat: str = "hair") -> dict:
    """某个部位的全部可选素材：{cat, items:[{id,name}]}。"""
    cat = (cat or "hair").lower()
    if cat not in CHAR_CATS:
        raise CliError(f"未知部位 {cat}（可选：{'/'.join(CHAR_CATS)}）", 2)
    ch = _char_nx()
    key = f"{cat}:{ch.stat().st_mtime}"
    lists = _char_cache["lists"]
    if key not in lists:
        if len(lists) > 30:
            lists.clear()
        out = _run(["nxchar", "list", CHAR_CATS[cat]], ch.parent, timeout=300)
        i = out.find("{")
        items = json.loads(out[i:]).get("items", []) if i >= 0 else []
        for it in items:
            it["id"] = str(it.get("id", "")).replace(".img", "")
            if cat == "skin":
                s = int(it.get("skin", 0))
                if not it.get("name"):
                    it["name"] = CHAR_SKINS[s] if s < len(CHAR_SKINS) and CHAR_SKINS[s] else f"Skin {s}"
        lists[key] = items
    return {"cat": cat, "items": lists[key]}


def c_char_icon(cat: str, iid: str) -> Path:
    """素材列表的小缩略图（stand1 第 0 帧的第一张图），缓存到 .cache/char/icon/。"""
    cat = (cat or "hair").lower()
    if cat not in CHAR_CATS or cat == "skin":
        raise CliError(f"没有 {cat} 的缩略图", 2)
    ch = _char_nx()
    iid = re.sub(r"\D", "", iid)[:8]
    if not iid:
        raise CliError("id 不合法", 2)
    out = CACHE / "char" / "icon" / f"{cat}_{iid}.png"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        _run(["nxchar", "icon", CHAR_CATS[cat], iid, str(out)], ch.parent, timeout=120)
    if not out.exists():
        raise CliError(f"{cat} {iid} 没有图片", 1)
    return out


def _char_spec(spec: dict) -> dict:
    """前端选装 -> nxchar 参数（顺手把 id 洗成 8 位数字）。"""
    out = {"skin": int(spec.get("skin") or 0),
           "actions": [str(a) for a in (spec.get("actions") or ["stand1"]) if a]}
    for k in CHAR_SLOTS:
        out[k] = re.sub(r"\D", "", str(spec.get(k) or ""))[:8]
    if not out["actions"]:
        out["actions"] = ["stand1"]
    if out["longcoat"]:                      # 套服盖住上衣+裤裙（客户端 has_overall 行为）
        out["coat"] = ""
        out["pants"] = ""
    return out


def _char_layer_xy(L: dict, A: dict) -> tuple[int, int]:
    """一层图层在角色坐标系里的左上角（与客户端 Texture::shift 同一套锚点算法）。

    角色坐标系 = 身体图 body 部件的 origin 为 (0,0)；
    各部位按 map 里的锚点（navel/neck/brow/hand/handMove）对齐到身体/头/手的对应点。
    """
    mp = L.get("map") or {}
    ox, oy = int(L.get("ox") or 0), int(L.get("oy") or 0)
    slot, z = L.get("slot"), (L.get("z") or "")

    def ref(name: str) -> list:
        return A.get(name) or [0, 0]

    def vec(name: str) -> list:
        return mp.get(name) or [0, 0]

    if slot == "body":
        if z == "handBelowWeapon" or "handMove" in mp:
            r, a = ref("handMove"), vec("handMove")
        else:
            r, a = ref("navel"), vec("navel")
        return r[0] - a[0] - ox, r[1] - a[1] - oy

    if slot == "head":                       # 头：neck 对齐，再按 headNeck 摆
        r, hn = ref("neck"), ref("headNeck")
        return r[0] - hn[0] - ox, r[1] - hn[1] - oy

    if slot in ("hair", "face", "cap") or z.startswith("cap"):
        r = (ref("neck")[0] - ref("headNeck")[0] + ref("headBrow")[0],
             ref("neck")[1] - ref("headNeck")[1] + ref("headBrow")[1])
        a = vec("brow") if "brow" in mp else [0, 0]
        return r[0] - a[0] - ox, r[1] - a[1] - oy

    if slot in ("shield", "weapon"):         # 武器/盾：看它挂在 handMove / hand / navel
        if "handMove" in mp:
            r, a = ref("handMove"), mp["handMove"]
        elif "hand" in mp:
            r, a = ref("armHand"), mp["hand"]
        else:
            r, a = ref("navel"), vec("navel")
        return r[0] - a[0] - ox, r[1] - a[1] - oy

    if "navel" in mp:                        # 衣服类：都挂在腰（navel）上
        r, a = ref("navel"), mp["navel"]
        return r[0] - a[0] - ox, r[1] - a[1] - oy

    return -ox, -oy


CHAR_CLIMB = {"rope", "ladder"}          # 客户端 Stance::is_climbing

# 爬绳/爬梯时客户端 CharLook::draw 走的是完全另一条分支（背对镜头）：
#   body → gloves → shoes → pants → top/mail → cape → head → 头发背面 → 帽子 → 背盾 → 背武器
# 两个关键差异：**不画脸**（所以不该有眼睛）、**后发画在头之后**（盖住后脑）。
_CLIMB_RANK = (("body", 10), ("glove", 11), ("shoes", 12),
               ("pants", 15), ("top", 17), ("mail", 17), ("cape", 18),
               ("head", 20), ("cap", 22), ("hair", 24),
               ("shield", 26), ("weapon", 28))


def _climb_rank(z: str, slot: str) -> int:
    key = (z or slot or "").lower()
    for name, rank in _CLIMB_RANK:
        if name in key:
            return rank
    return 50


def _char_rank(L: dict, action: str = "") -> int:
    if action in CHAR_CLIMB:
        return _climb_rank(L.get("z") or "", L.get("slot") or "")
    # 未知 z 名兜底到最底层（0）而不是高层——盖住脸比藏在后面糟糕得多
    return CHAR_ZRANK.get(L.get("z") or "", CHAR_ZSLOT.get(L.get("slot"), 0))


CHAR_DUMP_V = 4                          # dump 结构/规则有变时+1，旧缓存自动失效
                                         # v3: nxchar 帧枚举改为数字名子节点（帧号不再要求从 0 开始）
                                         # v4: nxchar 脸没有 default 表情时回退其它表情（0005xxxx 170 张脸）


def _char_dump(spec: dict) -> tuple[dict, Path, str]:
    """跑 nxchar dump，拿到每一帧的图层表 + 锚点（结果按选装哈希缓存）。"""
    sp = _char_spec(spec)
    ws = _char_nx().parent
    raw = json.dumps({**sp, "actions": sorted(sp["actions"])}, sort_keys=True)
    key = hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]
    outdir = CACHE / "char" / key
    jf = outdir / "layers.json"
    if jf.exists():
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            if data.get("v") == CHAR_DUMP_V:      # 旧规则（缺脸层/错层序）的缓存直接重来
                return data, outdir, key
        except Exception:                     # noqa: BLE001
            pass

    outdir.mkdir(parents=True, exist_ok=True)
    args = ["nxchar", "dump", "--out", str(outdir), "--skin", str(sp["skin"]),
            "--actions", ",".join(sp["actions"])]
    for k in CHAR_SLOTS:
        if sp[k]:
            args += [f"--{k}", sp[k]]
    out = _run(args, ws, timeout=600)
    i = out.find("{")
    if i < 0:
        raise CliError("nxchar 没有输出（Character.nx 可能不完整）", 1)
    data = json.loads(out[i:])
    data["v"] = CHAR_DUMP_V
    jf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data, outdir, key


# 进程内渲染结果 memo + 每键锁（2026-11-17 并行导出）：随机玩家按选装哈希
# 落 .cache/char/<key>/，两个线程抽到同一套选装时若并发渲染，会同时重写
# 同一批帧 PNG（内容相同但可能撕裂对方正在读的文件）——per-key 锁保证同 key
# 只渲一次，memo 让后续窗口直接复用结果（省掉重复合成）。
_CHAR_MEMO: "OrderedDict[str, dict]" = OrderedDict()
_CHAR_MEMO_CAP = 64
_CHAR_KEY_LOCKS: dict[str, threading.Lock] = {}


def c_char_render(spec: dict) -> dict:
    """把一套选装渲染成动画帧 PNG（1x 客户端像素），返回帧表 + 公共画布。"""
    sp = _char_spec(spec)
    raw = json.dumps({**sp, "actions": sorted(sp["actions"])}, sort_keys=True)
    ckey = hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]
    with _MEMO_LOCK:
        hit = _CHAR_MEMO.get(ckey)
        if hit is not None:
            _CHAR_MEMO.move_to_end(ckey)
            return hit
        kl = _CHAR_KEY_LOCKS.setdefault(ckey, threading.Lock())
    with kl:
        with _MEMO_LOCK:                       # 等锁期间可能已被别的线程渲好
            hit = _CHAR_MEMO.get(ckey)
            if hit is not None:
                _CHAR_MEMO.move_to_end(ckey)
                return hit
        res = _char_render_inner(sp)
        with _MEMO_LOCK:
            _CHAR_MEMO[ckey] = res
            while len(_CHAR_MEMO) > _CHAR_MEMO_CAP:
                _CHAR_MEMO.popitem(last=False)
        return res


def _char_plans(data: dict, outdir: Path) -> list[tuple]:
    """把 dump 帧表整理成 [(fr, layers, body), …]——与客户端同一套画层/过滤规则。"""
    frames = data.get("frames") or []
    if not frames:
        raise CliError("这套选装没有可渲染的帧（检查发型/身体 id 是否存在）", 1)
    plans = []
    for fr in frames:
        A = fr.get("anchors") or {}
        climbing = fr.get("action") in CHAR_CLIMB
        has_back_hair = any((L.get("z") or "") == "backHair" for L in fr.get("layers") or [])
        has_cap = any(L.get("slot") == "cap" for L in fr.get("layers") or [])
        layers = []
        for L in fr.get("layers") or []:
            if _is_noise(outdir / L["img"]):
                continue          # 国服加密噪点部件（无法还原）：整层不画，别把雪花贴到人身上
            if climbing and L.get("slot") == "face":
                continue                      # 背对镜头：脸不画（客户端 climb 分支没有 face）
            if L.get("slot") == "head" and re.search(
                    r"_(?:lefEar|highlefEar|ear)\.png$", L["img"]):
                continue                      # 皮肤头 img 里带 4 种耳朵画布（ear/lefEar/
                                              # highlefEar/humanEar），客户端只画 humanEar
                                              # （CharLook.cpp:134），其余是精灵种族备料，
                                              # 全画会把尖耳朵叠在人耳外面
            if (L.get("z") or "") == "hairOverHead" and has_cap:
                continue                      # 有帽子不画刘海（CharLook::draw 的 captype 分支只走 CAP）
            if climbing and has_back_hair and (L.get("z") or "") == "backHairBelowCap":
                continue                      # 无帽时只画整块后发，半盖版重叠会显双色边
            x, y = _char_layer_xy(L, A)
            layers.append((_char_rank(L, fr.get("action") or ""), x, y, outdir / L["img"], L))
        layers.sort(key=lambda t: t[0])       # 稳定排序：同层保持 dump 顺序
        body = next(((x, y, L) for _, x, y, _, L in layers
                     if L.get("slot") == "body"), None)
        plans.append((fr, layers, body))
    return plans


def _char_render_inner(spec: dict) -> dict:
    """c_char_render 的实际渲染（sp 已归一化，调用方持有 per-key 锁）。"""
    from PIL import Image
    data, outdir, key = _char_dump(spec)
    plans = _char_plans(data, outdir)

    x0 = min(x for _, ls, _b in plans for _, x, _, _, _ in ls)
    y0 = min(y for _, ls, _b in plans for _, _, y, _, _ in ls)
    x1 = max(x + L["w"] for _, ls, _b in plans for _, x, _, _, L in ls)
    y1 = max(y + L["h"] for _, ls, _b in plans for _, _, y, _, L in ls)
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)

    out = []
    for fr, layers, body in plans:
        # 脚底锚点：body 部件的 origin 在画布里的位置——客户端就是拿它对齐
        # 角色站位点的。合成画布是全动作的公共包围盒，没有这个锚点帧会悬空。
        if body:
            bx, by, BL = body
            ox = bx + int(BL.get("ox") or 0) - x0
            oy = by + int(BL.get("oy") or 0) - y0
        else:
            ox, oy = bw // 2, bh
        im = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        for _, x, y, png, _L in layers:
            try:
                with Image.open(png) as src:
                    im.alpha_composite(src.convert("RGBA"), (x - x0, y - y0))
            except Exception:                 # noqa: BLE001
                continue
        name = f"f_{fr['action']}_{fr['frame']}.png"
        im.save(outdir / name)
        out.append({"action": fr["action"], "frame": fr["frame"],
                    "delay": max(20, int(fr.get("delay") or 100)),
                    "url": f"/preview/char/{key}/{name}", "w": bw, "h": bh,
                    "ox": ox, "oy": oy})

    return {"key": key, "spec": sp, "box": [x0, y0, bw, bh],
            "frames": out, "dir": str(outdir)}


def c_char_export(spec: dict) -> dict:
    """导出这套选装的全部动画帧到 .exports/chars/<slug>/（附 manifest.csv）。"""
    res = c_char_render(spec)
    sp = res["spec"]
    slug = "s%d_%s_%s_%s_%s" % (sp["skin"], sp["hair"] or "nohair",
                                sp["face"] or "noface", sp["coat"] or "noco",
                                sp["pants"] or "nopants")
    outdir = EXPORTS / "chars" / re.sub(r"[^0-9A-Za-z_]+", "_", slug)
    if outdir.exists():
        drop_dir(outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    src = Path(res["dir"])
    rows = ["action,frame,delay,file,w,h,ox,oy"]
    files = []
    for f in res["frames"]:
        p = src / Path(f["url"]).name
        if not p.exists():
            continue
        (outdir / p.name).write_bytes(p.read_bytes())
        files.append(p.name)
        rows.append(f"{f['action']},{f['frame']},{f['delay']},{p.name},"
                    f"{f['w']},{f['h']},{res['box'][0]},{res['box'][1]}")
    (outdir / "manifest.csv").write_text("\r\n".join(rows) + "\r\n", encoding="utf-8")
    (outdir / "look.json").write_text(json.dumps(sp, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    return {"dir": str(outdir), "count": len(files), "files": files,
            "box": res["box"], "spec": sp}


def c_char_sheet(spec: dict) -> dict:
    """这套选装的全部动作帧拼成一张大图（sprite sheet）→ .exports/chars/<slug>/sheet.png。

    布局：每个动作一行，列 = 帧序号（不足的动作留空格）。
    sheet.json 记录每个格子的动作/帧号/延迟/脚底锚点，游戏引擎按格取帧即可。
    """
    from PIL import Image
    res = c_char_export(spec)
    frames = c_char_render(spec)["frames"]   # c_char_export 不带逐帧元数据，这里单独取
    outdir = Path(res["dir"])
    src = Path(res["dir"])  # same dir; frames already copied in
    res["frames"] = frames
    actions: list[str] = []
    for f in frames:
        if f["action"] not in actions:
            actions.append(f["action"])
    n_cols = max(1, max(sum(1 for f in frames if f["action"] == a)
                        for a in actions))
    bw, bh = res["box"][2], res["box"][3]
    pad = 2
    cell_w, cell_h = bw + pad, bh + pad
    sheet = Image.new("RGBA", (cell_w * n_cols, cell_h * len(actions)), (0, 0, 0, 0))
    cells = []
    for r, act in enumerate(actions):
        act_frames = sorted((f for f in frames if f["action"] == act),
                            key=lambda f: f["frame"])
        for c, f in enumerate(act_frames):
            px, py = c * cell_w, r * cell_h
            with Image.open(src / Path(f["url"]).name) as im:
                sheet.alpha_composite(im.convert("RGBA"), (px, py))
            cells.append({"action": act, "frame": f["frame"], "delay": f["delay"],
                          "x": px, "y": py, "w": f["w"], "h": f["h"],
                          "ox": f["ox"] + px, "oy": f["oy"] + py,
                          "row": r, "col": c})
    sheet.save(outdir / "sheet.png")
    (outdir / "sheet.json").write_text(json.dumps({
        "version": 1,
        "cell": [cell_w, cell_h],
        "rows": actions,
        "cols": n_cols,
        "source_box": res["box"],
        "cells": cells,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    return {**res, "sheet": str(outdir / "sheet.png"),
            "sheet_cells": len(cells), "actions": actions}


def c_char_parts_sheet(spec: dict) -> dict:
    """这套选装的身体部件分开导出 → .exports/chars/<slug>-parts/。

    full.png = 合成小人的整版 sheet（参照）；parts/<slot>.png = 按部件合并的
    近似图（仅预览用）；parts/layers/<slot>_<z>.png = 按 (slot, z) 精确分层的
    sheet。所有图共用同一套网格（格子 = 全动作公共包围盒，层画在格内绝对
    位置）；parts.json 的 cells[].order 是每格的真实绘制顺序（key 可重复：
    同一部件的层会穿插在其他部件上下），按序叠 layers/* 即可复现 full.png。
    """
    from PIL import Image
    sp = _char_spec(spec)
    data, outdir, key = _char_dump(sp)
    plans = _char_plans(data, outdir)
    x0 = min(x for _, ls, _b in plans for _, x, _, _, _ in ls)
    y0 = min(y for _, ls, _b in plans for _, _, y, _, _ in ls)
    x1 = max(x + L["w"] for _, ls, _b in plans for _, x, _, _, L in ls)
    y1 = max(y + L["h"] for _, ls, _b in plans for _, _, y, _, L in ls)
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)

    actions: list[str] = []
    for fr, _ls, _b in plans:
        if fr["action"] not in actions:
            actions.append(fr["action"])
    n_cols = max(1, max(sum(1 for fr, _ls, _b in plans if fr["action"] == a)
                        for a in actions))

    slug = "s%d_%s_%s_%s_%s" % (sp["skin"], sp["hair"] or "nohair",
                                sp["face"] or "noface", sp["coat"] or "noco",
                                sp["pants"] or "nopants")
    out = EXPORTS / "chars" / (re.sub(r"[^0-9A-Za-z_]+", "_", slug) + "-parts")
    if out.exists():
        drop_dir(out)
    (out / "parts").mkdir(parents=True, exist_ok=True)

    slots: list[str] = []
    keys: list[str] = []
    def lkey(L: dict) -> str:
        return f"{L.get('slot')}_{L.get('z') or 'base'}"
    for _fr, ls, _b in plans:
        for _rank, _x, _y, _png, L in ls:
            if L.get("slot") and L["slot"] not in slots:
                slots.append(L["slot"])
            k = lkey(L)
            if k not in keys:
                keys.append(k)
    # 全局层序 =（层级值，首次出现序）：层级打平的相邻层每帧顺序一致，
    # 这样按 key 拆出的单层图按序叠回才能逐像素复现 full.png
    key_rank = {}
    for _fr, ls, _b in plans:
        for rank, _x, _y, _png, L in ls:
            key_rank.setdefault(lkey(L), rank)
    key_order = {k: i for i, (k, _r) in enumerate(
        sorted(key_rank.items(), key=lambda kv: (kv[1], keys.index(kv[0]))))}
    for _fr, ls, _b in plans:
        ls.sort(key=lambda t: (t[0], key_order[lkey(t[4])]))
    # 画格子：slot=None 画整人（full），其余只画该 slot 的层
    def draw_sheet(match, dest: Path) -> None:
        im = Image.new("RGBA", (bw * n_cols, bh * len(actions)), (0, 0, 0, 0))
        counters: dict[str, int] = {}
        for fr, ls, _b in plans:
            r = actions.index(fr["action"])
            c = counters.get(fr["action"], 0)
            counters[fr["action"]] = c + 1
            for _rank, x, y, png, L in ls:
                if not match(L):
                    continue
                try:
                    with Image.open(png) as part:
                        im.alpha_composite(part.convert("RGBA"),
                                           (x - x0 + c * bw, y - y0 + r * bh))
                except Exception:                 # noqa: BLE001
                    continue
        im.save(dest)

    draw_sheet(lambda L: True, out / "full.png")
    for s in slots:
        draw_sheet(lambda L, _s=s: L.get("slot") == _s, out / "parts" / f"{s}.png")
    (out / "layers").mkdir(exist_ok=True)
    for k in keys:
        draw_sheet(lambda L, _k=k: f"{L.get('slot')}_{L.get('z') or 'base'}" == _k,
                   out / "layers" / (re.sub(r"[^0-9A-Za-z_]+", "_", k) + ".png"))

    # atlas.png：紧凑平铺——每块内每个动作一行、只铺到该动作实际帧数为止；
    # 块按部件类别分组（full → 逐 (slot, z) 精确层 → 各部件合并预览），
    # 每格的绝对坐标记在 parts.json 的 atlas.blocks[].cells 里。
    def block_frames(match):
        counters: dict[str, int] = {}
        out_b = []
        for fr, ls, _b in plans:
            if not any(match(L) for _r, _x, _y, _p, L in ls):
                continue
            c = counters.get(fr["action"], 0)
            counters[fr["action"]] = c + 1
            out_b.append((fr, c, [t for t in ls if match(t[4])]))
        return out_b

    blocks = [("full", out / "full.png", lambda L: True)]
    for k in keys:
        blocks.append((f"layer:{k}",
                       out / "layers" / (re.sub(r"[^0-9A-Za-z_]+", "_", k) + ".png"),
                       (lambda _k=k: (lambda L: lkey(L) == _k))(k)))
    for s in slots:
        blocks.append((f"part:{s}", out / "parts" / f"{s}.png",
                       (lambda _s=s: (lambda L: L.get("slot") == _s))(s)))
    block_w = (bw + 2) * n_cols - 2
    atlas = Image.new("RGBA", (block_w, (bh + 2) * len(blocks)), (0, 0, 0, 0))
    binfo = []
    for bi, (name, path, match) in enumerate(blocks):
        y0 = bi * (bh + 2)
        cells_b = []
        for fr, c, layers_b in block_frames(match):
            r = actions.index(fr["action"])
            x = c * (bw + 2)
            y = y0 + r * bh
            for _rank, px, py, png, L in layers_b:
                try:
                    with Image.open(png) as part:
                        atlas.alpha_composite(part.convert("RGBA"),
                                              (x + px - x0, y + py - y0))
                except Exception:                 # noqa: BLE001
                    continue
            cells_b.append({"action": fr["action"], "frame": fr["frame"],
                            "x": x, "y": y})
        binfo.append({"name": name,
                      "file": str(path.relative_to(out)),
                      "y": y0, "cells": cells_b})
    atlas.save(out / "atlas.png")

    # 叠回顺序：按各部件在非攀爬帧里的层级值（z-rank）取中位数排序。
    # 爬绳/爬梯动作客户端走另一条分支，顺序不同，parts.json 里不承诺这两个动作。
    slot_rank: dict[str, list[int]] = {}
    for fr, ls, _b in plans:
        if fr["action"] in CHAR_CLIMB:
            continue
        for rank, _x, _y, _png, L in ls:
            if L.get("slot"):
                slot_rank.setdefault(L["slot"], []).append(rank)
    order = sorted(slot_rank, key=lambda s: sorted(slot_rank[s])[len(slot_rank[s]) // 2])

    # 每格的真实绘制顺序（按帧记录，slot 可重复出现：如 body 的手臂层在衣服上下各一段）
    cells = []
    counters: dict[str, int] = {}
    for fr, ls, _b in plans:
        seq = []
        for _rank, _x, _y, _png, L in ls:
            s = lkey(L)
            if s and (not seq or seq[-1] != s):
                seq.append(s)
        counters[fr["action"]] = counters.get(fr["action"], 0)
        cells.append({"action": fr["action"], "frame": fr["frame"],
                      "row": actions.index(fr["action"]),
                      "col": counters[fr["action"]],
                      "order": seq})
        counters[fr["action"]] += 1

    (out / "parts.json").write_text(json.dumps({
        "version": 1,
        "cell": [bw, bh],
        "rows": actions,
        "cols": n_cols,
        "slots": slots,
        "layer_order": order,
        "layer_keys": keys,
        "cells": cells,
        "atlas": {"file": "atlas.png", "blocks": binfo},
        "full": str(out / "full.png"),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"dir": str(out), "slots": slots, "actions": actions,
            "cell": [bw, bh], "cols": n_cols, "rows": len(actions)}


# ---------------------------------------------------------------- 技能特效

_skill_cache: dict = {"lists": {}}


def _skill_nx() -> Path:
    sk = _nx_dir() / "Skill.nx"
    if not sk.exists():
        hint = "国服数据源还没转换 Skill.nx（工作区卡片点「转换」会一起生成）" \
            if _cn_mode() is not None else "先转换 Skill.wz"
        raise CliError(f"没有 Skill.nx —— {hint}", 1)
    return sk


def _png_noise_flag(path: Path) -> bool | None:
    """判断一张特效帧 PNG 是不是国服加密位图解不出来的噪点。

    国服客户端对部分位图做了运行时解密：WZ 里的像素就是被打散的密文
    （alpha 完好、RGB 逐像素随机），wz2nx/nxskill 拿到什么就导什么，
    没有客户端密钥还原不了——只能识别出来剔除，别把雪花图摆上台面。
    判据（用 6659 张真图案 + 已知密文标定，2026-11-09）：
    真图案有大量「相邻像素几乎相同」的平坦区（p5=0.243），密文几乎没有
    （max≈0.11）；密文的颜色重复率显著更低（uniq 0.42~0.56），而 flat 低
    的真图案（描边/反锯齿小部件）uniq 都 <0.39。双条件同时满足才判噪点：
    flat >= 0.15 → 真图案；flat < 0.15 且 uniq > 0.40 → 噪点。
    注意 alpha 通道不被加密，噪点帧的轮廓/射线都还在（缩小看像灰雾、
    1:1 看才是彩色雪花），别被缩略图骗了。
    两类已证实误杀场景（v3 修正，2026-11-10）：
    1. 小物件（红伞蘑菇 15×24，op 229px）：跨过小图守卫后，抗锯齿边缘
       拉低 flat、渐变色拉高 uniq，被判噪。守卫提到 300px。
    2. 死亡残影帧（alpha 大多 40~85 的渐隐轮廓+尘土粒子，r128=0.18~0.22）：
       灰白渐变+粒子同样触发双条件。加渐隐守卫：实像素（alpha>128）占比
       <0.30 时不表态——密文帧的 alpha 来自原画，主体都是实心的
       （实测密文 0.63~0.68、真怪 0.83）。"""
    import numpy as np
    from PIL import Image

    try:
        with Image.open(path) as im:
            a = np.asarray(im.convert("RGBA"), dtype=np.int32)
    except Exception:                     # noqa: BLE001
        return None                       # 读不了图不表态
    op = a[:, :, 3] > 40
    n_op = int(op.sum())
    if n_op < 300:
        return None                       # 像素太少判断不了，保留
    if int((a[:, :, 3] > 128).sum()) / n_op < 0.30:
        return None                       # 渐隐残影帧（死亡淡出/尘土），保留
    rgb = a[:, :, :3]
    m1 = op[:, 1:] & op[:, :-1]
    m2 = op[1:, :] & op[:-1, :]
    n = int(m1.sum() + m2.sum())
    if n < 100:
        return None
    d1 = np.abs(rgb[:, 1:, :] - rgb[:, :-1, :]).max(axis=2)
    d2 = np.abs(rgb[1:, :, :] - rgb[:-1, :, :]).max(axis=2)
    flat = (int(((d1 < 8) & m1).sum()) + int(((d2 < 8) & m2).sum())) / n
    if flat >= 0.15:                      # 平坦区够多 = 真图案
        return False
    key = rgb[op][:, 0] * 65536 + rgb[op][:, 1] * 256 + rgb[op][:, 2]
    if len(np.unique(key)) / int(op.sum()) <= 0.40:  # 颜色大量重复 = 真图案
        return False
    return True


_NOISE_MEMO: dict[str, bool] = {}


def _is_noise(path: Path) -> bool:
    """_png_noise_flag 的记忆化版（None/读不了都按「不噪」处理）。

    同一张图在怪物/人物/技能多条链路反复遇到，按 路径+mtime 记结论，
    换缓存重导后自动失效。"""
    try:
        key = f"{path}|{path.stat().st_mtime_ns}"
    except OSError:
        return False
    v = _NOISE_MEMO.get(key)
    if v is None:
        v = _png_noise_flag(path) is True
        if len(_NOISE_MEMO) > 4096:
            _NOISE_MEMO.clear()
        _NOISE_MEMO[key] = v
    return v


def _strip_noise_anims(anims: dict) -> dict:
    """剔除动画帧表里的加密噪点帧；整条动作全噪就把这个动作去掉。

    国服对部分位图做运行时解密，WZ 里的像素就是密文（alpha 完好、RGB
    逐像素随机），没有密钥还原不了——识别出来不上台面。怪物链接路
    （图标/战斗页/地图合成/素材预览）统一走这里。"""
    out = {}
    for act, frs in anims.items():
        good = [fr for fr in frs if not _is_noise(fr[0])]
        if good:
            out[act] = good
    return out

# 技能特效图层分类 -----------------------------------------------------------
# Skill.nx 的序列名有官方约定：hit=命中目标、affected=目标身上的状态、ball=弹道、
# effect/prepare/keydown/special=本体施法、screen=全屏、summon=召唤物、tile=地面。
# 这里只按节点名做静态归类，confidence 明确写出来，浏览器端按 category 上色/摆位。
_SKILL_LAYER_LABELS = {
    "target": "命中/贴怪", "projectile": "弹道", "caster": "施法本体",
    "screen": "全屏", "summon": "召唤物", "tile": "地面/区域",
    "number": "数字/文字", "unknown": "未分类",
}
_SKILL_SUFFIX = r"(?:\d+(?:[_/\-].*)?|[_/\-].*)?"
_SKILL_TARGET_RE = re.compile(
    r"^(?:special)?(?:affected|effected)" + _SKILL_SUFFIX + r"$", re.I)
_SKILL_HIT_RE = re.compile(r"^hit" + _SKILL_SUFFIX + r"$", re.I)
_SKILL_MOB_RE = re.compile(r"^mob" + _SKILL_SUFFIX + r"$", re.I)
_SKILL_NUMBER_RE = re.compile(r"^numbers?" + _SKILL_SUFFIX + r"$", re.I)
_SKILL_PROJ_RE = re.compile(
    r"^(?:flip)?ball" + _SKILL_SUFFIX + r"$|^shootobj(?:[_/\-].*)?$", re.I)
_SKILL_CASTER_RE = re.compile(
    r"^(?:effect|effectcash|prepare|keydown(?:end)?|repeat|special|rusheffect|"
    r"customeffect|loop(?:eff)?|start|end|finish|mode|action|state|"
    r"effect_ple|effect_t|effect_f|effect_summon)" + _SKILL_SUFFIX + r"$", re.I)


def _skill_seq_layer(name: str) -> dict:
    """把一个特效序列名归到可视化图层，带置信度和原因（不改原始 manifest）。"""
    raw = (name or "").strip()
    n = raw.replace("\\", "/").lower()
    base = n.split("/", 1)[0]
    if _SKILL_HIT_RE.match(n):
        layer, conf, why = "target", "high", "节点名 hit：命中瞬间贴在目标身上"
    elif _SKILL_TARGET_RE.match(n):
        layer, conf, why = "target", "high", "节点名 affected/specialAffected：目标状态或残留特效"
    elif _SKILL_MOB_RE.match(n):
        layer, conf, why = "target", "medium", "节点名 mob：通常贴在目标怪身上"
    elif _SKILL_NUMBER_RE.match(n):
        layer, conf, why = "number", "high", "节点名 number：浮动数字/文字"
    elif _SKILL_PROJ_RE.match(n):
        layer, conf, why = "projectile", "high", "节点名 ball/flipBall：飞行弹道"
    elif base.startswith("summon"):
        layer, conf, why = "summon", "high", "节点名 summon：召唤物自身动画"
    elif base.startswith("tile") or n in ("cdoor", "mdoor", "sdoor", "tdoor"):
        layer, conf, why = "tile", "medium", "节点名 tile/door：地面或区域布置"
    elif base.startswith("screen") or n.startswith("screen_"):
        layer, conf, why = "screen", "high", "节点名 screen：全屏或大范围特效"
    elif _SKILL_CASTER_RE.match(n):
        layer, conf, why = "caster", "medium", "节点名属于施法/循环/前摇后摇，通常挂在人物或场景锚点"
    else:
        layer, conf, why = "unknown", "low", "节点名不在已知约定里，按施法层兜底显示"
    return {"layer": layer, "layer_label": _SKILL_LAYER_LABELS[layer],
            "confidence": conf, "layer_reason": why}


def _skill_seq_attack_kind(name: str) -> str:
    """攻击命中帧判定：hit 是攻击命中，mob 仅作附带目标层参考。"""
    parts = str(name or "").replace("\\", "/").lower().split("/")
    if any(_SKILL_HIT_RE.match(part) for part in parts):
        return "hit"
    if any(_SKILL_MOB_RE.match(part) for part in parts):
        return "mob"
    return ""


def c_skill_jobs() -> dict:
    """技能职业卷列表：{jobs:[{id,skills}]}（按 mtime 缓存）。"""
    sk = _skill_nx()
    key = f"jobs:{sk.stat().st_mtime}"
    if key not in _skill_cache["lists"]:
        out = _run(["nxskill", "jobs"], sk.parent, timeout=300)
        i = out.find("{")
        data = json.loads(out[i:]) if i >= 0 else {"jobs": []}
        _skill_cache["lists"][key] = data["jobs"]
        if len(_skill_cache["lists"]) > 60:
            _skill_cache["lists"].clear()
            _skill_cache["lists"][key] = data["jobs"]
    return {"jobs": _skill_cache["lists"][key]}


def c_skill_list(job: str) -> dict:
    """一个职业卷下的全部技能：{items:[{id,name,icon,effects:[...]}]}。"""
    sk = _skill_nx()
    job = re.sub(r"\D", "", str(job))[:6]
    if not job:
        raise CliError("职业卷 id 不合法", 2)
    key = f"{job}:{sk.stat().st_mtime}"
    if key not in _skill_cache["lists"]:
        out = _run(["nxskill", "list", job], sk.parent, timeout=300)
        i = out.find("{")
        data = json.loads(out[i:]) if i >= 0 else {"items": []}
        _skill_cache["lists"][key] = data["items"]
        if len(_skill_cache["lists"]) > 60:
            _skill_cache["lists"].clear()
            _skill_cache["lists"][key] = data["items"]
    return {"job": job, "items": _skill_cache["lists"][key]}


def c_skill_export(job: str, skill: str) -> dict:
    """导出一个技能的全部特效序列（帧 PNG + manifest.json），缓存到 .cache/skill/。"""
    sk = _skill_nx()
    job = re.sub(r"\D", "", str(job))[:6]
    skill = re.sub(r"\D", "", str(skill))[:12]
    if not job or not skill:
        raise CliError("技能 id 不合法", 2)
    outdir = CACHE / "skill" / job / skill
    if not (outdir / "manifest.json").exists():
        if outdir.exists():
            drop_dir(outdir)
        outdir.parent.mkdir(parents=True, exist_ok=True)
        _run(["nxskill", "export", "--job", job, "--skill", skill,
              "--out", str(outdir)], sk.parent, timeout=600)
    mf = outdir / "manifest.json"
    if not mf.exists():
        raise CliError("这个技能没有任何特效帧", 1)
    man = json.loads(mf.read_text(encoding="utf-8"))
    # 旧缓存没有等级字段；从技能列表补回，避免升级后必须清空 .cache/skill 才能生效。
    try:
        for item in c_skill_list(job).get("items") or []:
            if str(item.get("id") or "") == skill:
                man["level"] = _skill_hit_int(item.get("level"))
                man["req_level"] = _skill_hit_int(item.get("req_level"))
                break
    except Exception:                     # noqa: BLE001 - 等级元数据可选，不阻断导出
        pass
    # 剔除国服加密位图的噪点帧（判定结果缓存到 _noise.json，manifest 没变不重算；
    # v3 = 判据修正版（小物件/渐隐帧守卫），旧结论全部作废重算）
    bad: set[str] = set()
    verdict_p = outdir / "_noise.json"
    stamp = mf.stat().st_mtime
    try:
        saved = json.loads(verdict_p.read_text(encoding="utf-8"))
        if saved.get("mtime") == stamp and saved.get("v") == 3:
            bad = set(saved.get("bad") or [])
    except Exception:                     # noqa: BLE001
        saved = None
    if saved is None:
        bad = {fr["img"]
               for seq in man.get("seqs") or []
               for fr in seq.get("frames") or []
               if (outdir / fr["img"]).exists() and _png_noise_flag(outdir / fr["img"])}
        verdict_p.write_text(json.dumps({"v": 3, "mtime": stamp, "bad": sorted(bad)}),
                             encoding="utf-8")
    seqs = []
    for seq in man.get("seqs") or []:
        frs = seq.get("frames") or []
        good = [fr for fr in frs if fr["img"] not in bad]
        if not good:
            continue
        if len(good) * 3 < len(frs) * 2:
            continue                        # 噪点超过 1/3：整条序列缺帧跳闪，干脆丢掉
        seqs.append({**seq, "frames": good})
    man = {**man, "seqs": seqs}
    for seq in man.get("seqs") or []:
        for fr in seq.get("frames") or []:
            # 国服 Skill.nx 的帧节点没有 origin，nxskill 写出的 ax/ay 全是
            # (0,0)（= 贴图左上角）。按中心兜底：命中/施法特效绕锚点环绕更自然。
            if not fr.get("ax") and not fr.get("ay"):
                fr["ax"], fr["ay"] = (fr.get("w") or 0) // 2, (fr.get("h") or 0) // 2
            fr["url"] = "/preview/skill/" + job + "/" + skill + "/" + fr["img"]
    for i, ic in enumerate(man.get("icons") or []):
        man["icons"][i] = "/preview/skill/" + job + "/" + skill + "/" + ic
    # 给每条序列补图层标注。分类只依赖节点名，不改动 nxskill 导出的原始 PNG。
    for seq in man.get("seqs") or []:
        seq.update(_skill_seq_layer(seq.get("name") or ""))
    return {"job": job, "id": skill, "dir": str(outdir), "manifest": man}


def c_skill_export_to(job: str, skill: str) -> dict:
    """把一个技能的全部特效（帧 PNG + manifest.json）导出到 .exports/skills/。"""
    res = c_skill_export(job, skill)
    outdir = EXPORTS / "skills" / res["job"] / res["id"]
    if outdir.exists():
        drop_dir(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    files = []
    for p in sorted(Path(res["dir"]).iterdir()):
        if p.is_file():
            if p.suffix == ".png" and _is_noise(p):
                continue          # 加密噪点帧不进导出包（判定复用 _noise.json 结论）
            (outdir / p.name).write_bytes(p.read_bytes())
            files.append(p.name)
    return {"dir": str(outdir), "count": len(files), "files": files}


def c_skill_export_hits(job: str, skill: str) -> dict:
    """只导出某个技能里贴目标/命中层的帧，供 YOLO 做「怪物受击」对照素材。"""
    res = c_skill_export(job, skill)
    seqs = [q for q in (res["manifest"].get("seqs") or [])
            if q.get("layer") == "target" and q.get("frames")]
    outdir = EXPORTS / "skill_hits" / res["job"] / res["id"]
    if outdir.exists():
        drop_dir(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    src_root = Path(res["dir"])
    for seq in seqs:
        for fr in seq["frames"]:
            src = src_root / fr["img"]
            if not src.is_file():
                continue
            dst = outdir / fr["img"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            files.append(fr["img"])
    man = {k: v for k, v in res["manifest"].items() if k not in ("seqs", "icons")}
    man["seqs"] = seqs
    man["hit_only"] = True
    (outdir / "manifest.json").write_text(
        json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"dir": str(outdir), "count": len(files), "files": files,
            "seqs": [q["name"] for q in seqs]}


def c_skill_hit_index() -> dict:
    """扫描全部技能，列出带贴怪/命中特效的技能，直接写到 .exports/skill_layers/。"""
    sk = _skill_nx()
    outdir = EXPORTS / "skill_layers"
    jobs_out = _run(["nxskill", "jobs"], sk.parent, timeout=300)
    p = jobs_out.find("{")
    jobs = (json.loads(jobs_out[p:]).get("jobs") if p >= 0 else []) or []
    rows: list[dict] = []
    by_layer: Counter = Counter()
    n_skills = 0
    for job in jobs:
        jid = str(job.get("id") or "")
        if not str(job.get("skills") or 0).isdigit() or int(job["skills"]) <= 0:
            continue
        out = _run(["nxskill", "list", jid], sk.parent, timeout=300)
        i = out.find("{")
        if i < 0:
            continue
        try:
            items = (json.loads(out[i:]).get("items") or [])
        except Exception:                       # noqa: BLE001 - 单个职业卷坏了跳过
            continue
        for it in items:
            n_skills += 1
            effects = [str(x) for x in (it.get("effects") or [])]
            tags = [_skill_seq_layer(e) for e in effects]
            for t in tags:
                by_layer[t["layer"]] += 1
            targets = [e for e, t in zip(effects, tags) if t["layer"] == "target"]
            if not targets:
                continue
            rows.append({"job": jid, "id": str(it.get("id") or ""),
                         "name": str(it.get("name") or ""),
                         "level": int(it.get("level") or 0),
                         "req_level": int(it.get("req_level") or 0),
                         "target_effects": targets, "all_effects": effects})

    outdir.mkdir(parents=True, exist_ok=True)
    jsonl = outdir / "hit_skills.jsonl"
    csv_path = outdir / "hit_skills.csv"
    with jsonl.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["job", "skill_id", "name", "level", "req_level",
                    "target_effects", "all_effects"])
        for row in rows:
            w.writerow([row["job"], row["id"], row["name"], row["level"],
                        row["req_level"], " ".join(row["target_effects"]),
                        " ".join(row["all_effects"])])
    summary = {"skills": n_skills, "hit_skills": len(rows),
               "by_layer": dict(by_layer),
               "files": [str(jsonl), str(csv_path)]}
    (outdir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"dir": str(outdir), "skills": n_skills, "hit_skills": len(rows),
            "by_layer": dict(by_layer), "sample": rows[:20],
            "jsonl": str(outdir / "hit_skills.jsonl"),
            "csv": str(outdir / "hit_skills.csv")}


# 伤害数字库（Effect/BasicEff.img 里的 No* 数字集） ----------------------------

DMG_DIR = CACHE / "dmg"
DMG_SETS = DMG_DIR / "sets.json"

_DMG_CN = {
    "NoRed0": "普通伤害（红，默认；带 Miss/防御/抵抗）", "NoRed1": "红色样式 1",
    "NoRed2": "红色样式 2", "NoRed3": "红色样式 3",
    "NoBlue0": "蓝色样式 0", "NoBlue1": "蓝色样式 1",
    "NoGreen0": "绿色样式 0", "NoGreen1": "绿色样式 1",
    "NoViolet0": "紫色样式 0（带 Miss/防御）", "NoViolet1": "紫色样式 1",
    "NoCri0": "暴击样式 0", "NoCri1": "暴击样式 1", "NoCri2": "暴击样式 2",
    "NoCri3": "暴击样式 3", "NoBattleH": "战斗力数字", "NoNaval0": "海战数字（带逗号）",
    "EffNumber": "特效数字", "AquaPointNumber": "水点数",
}
_cls_dmg_memo: dict = {"key": None, "sets": []}


class _Nx:
    """只读 NoLifeNx 格式：mmap 节点表 / 字符串表 / 位图表（LZ4 → BGRA → PNG）。

    伤害数字库专用的小读器（原生工具都是整 img 级导出，取几个 No* 子树用
    Python 直接读更省事）。节点 20 字节：name(u32) children(u32) num(u16)
    type(u16) + 8 字节值联合体。"""

    def __init__(self, path: Path):
        import mmap as _mmap
        self._f = open(path, "rb")
        self._mm = _mmap.mmap(self._f.fileno(), 0, access=_mmap.ACCESS_READ)
        if self._mm[:4] != b"PKG4":
            raise CliError(f"{path.name} 不是 NX 文件", 1)
        self._no, = struct.unpack_from("<Q", self._mm, 8)
        self._so, = struct.unpack_from("<Q", self._mm, 20)
        self._bo, = struct.unpack_from("<Q", self._mm, 32)

    def close(self) -> None:
        """必须显式关：mmap 占着的文件在 Windows 上没法 rename/删（drop_dir 会静默失败）。"""
        try:
            self._mm.close()
            self._f.close()
        except BaseException:
            pass

    def _str(self, i: int) -> str:
        pos, = struct.unpack_from("<Q", self._mm, self._so + i * 8)
        ln, = struct.unpack_from("<H", self._mm, pos)
        return self._mm[pos + 2:pos + 2 + ln].decode("utf-8", "replace")

    def node(self, i: int):
        """→ (name, first_child, count, type, value)；value 依类型：int/float/str/
        (x,y) 向量 / (index,w,h) 位图。"""
        o = self._no + i * 20
        name, first = struct.unpack_from("<2I", self._mm, o)
        num, ty = struct.unpack_from("<2H", self._mm, o + 8)
        v = None
        if ty == 1:
            v = struct.unpack_from("<q", self._mm, o + 12)[0]
        elif ty == 2:
            v = struct.unpack_from("<d", self._mm, o + 12)[0]
        elif ty == 3:
            v = self._str(struct.unpack_from("<I", self._mm, o + 12)[0])
        elif ty == 4:
            v = struct.unpack_from("<2i", self._mm, o + 12)
        elif ty == 5:
            v = struct.unpack_from("<IHH", self._mm, o + 12)
        return self._str(name), first, num, ty, v

    def child(self, i: int, key: str) -> int | None:
        _, first, num, _, _ = self.node(i)
        for k in range(num):
            ci = first + k
            if self.node(ci)[0] == key:
                return ci
        return None

    def find(self, path: str) -> int | None:
        cur = 0
        for part in path.split("/"):
            cur = self.child(cur, part)
            if cur is None:
                return None
        return cur

    def png(self, bmp) -> bytes:
        """位图 (index,w,h) → PNG bytes。NX 位图数据是 LZ4 块压缩的 BGRA。"""
        import io
        import lz4.block
        from PIL import Image
        idx, w, h = bmp
        pos, = struct.unpack_from("<Q", self._mm, self._bo + idx * 8)
        ln, = struct.unpack_from("<I", self._mm, pos)
        raw = lz4.block.decompress(self._mm[pos + 4:pos + 4 + ln],
                                   uncompressed_size=w * h * 4)
        img = Image.frombytes("RGBA", (w, h), bytes(raw))     # 字节序实际是 BGRA
        r, g, b, a = img.split()
        buf = io.BytesIO()
        Image.merge("RGBA", (b, g, r, a)).save(buf, "PNG")
        return buf.getvalue()


def _dmg_effect_dir() -> Path | None:
    """国服数据的 Effect 卷（伤害数字在 Effect/BasicEff.img 里）。"""
    data = _cn_mode()
    if data is None:
        return None
    eff = data / "Effect"
    return eff if (eff / "Effect_000.wz").is_file() else None


def _dmg_ready() -> bool:
    return DMG_SETS.is_file()


def _dmg_state() -> dict:
    if _cn_mode() is None and _cls_w_dir() is not None:
        # 怀旧服模式：伤害数字直接来自已缓存的 Effect/BasicEff，不再要求
        # 国服 Effect_000.wz / .cache\dmg。
        try:
            st = json.loads(CLS_ASSET_STATE.read_text(encoding="utf-8"))
            n = int(((st.get("summary") or {}).get("effect") or {}).get("count") or 0)
        except (OSError, ValueError):
            n = 0
        return {"dir": str(CLS_ASSETS), "ready": n > 0, "count": n,
                "mode": "cls"}
    eff = _dmg_effect_dir()
    n = 0
    if eff is not None and _dmg_ready():
        try:
            n = len(json.loads(DMG_SETS.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            n = 0
    return {"dir": str(eff) if eff else None, "ready": _dmg_ready(),
            "count": n, "mode": "cn"}


def _cls_dmg_sets() -> list[dict]:
    """怀旧服 BasicEff 数字集：从逐帧 PNG 缓存直接组装 ("0".."9", Miss…)。"""
    catalog = _cls_asset_catalog()
    stamp = str(catalog.get("stamp") or "")
    if _cls_dmg_memo.get("key") == stamp:
        return _cls_dmg_memo.get("sets") or []
    groups = ((catalog.get("assets") or {}).get("effect") or {})
    items = groups.get("BasicEff") or {}
    specials = {"miss", "guard", "resist", "counter", "shot", "critical"}
    sets: list[dict] = []
    for ident, ent in items.items():
        name = str(ent.get("name") or ident)
        if not (name.startswith("No") or name in ("EffNumber", "AquaPointNumber")):
            continue
        try:
            d = c_cls_asset_detail("effect", "BasicEff", str(ident))
        except CliError:
            continue
        frames: dict[str, dict] = {}
        for seq in (d.get("manifest") or {}).get("seqs") or []:
            seq_name = str(seq.get("name") or "")
            for fr in seq.get("frames") or []:
                if seq_name in ("effect", "default"):
                    k = str(int(fr.get("frame") or 0))
                elif seq_name.lower() in specials:
                    k = seq_name
                else:
                    continue
                if k not in frames:
                    frames[k] = {
                        "k": k, "w": int(fr.get("w") or 0),
                        "h": int(fr.get("h") or 0),
                        "ox": int(fr.get("ox") or 0),
                        "oy": int(fr.get("oy") or 0),
                        "url": fr.get("url") or "",
                    }
        if not all(d in frames for d in "0123456789"):
            continue
        sets.append({"id": str(ident), "cn": _DMG_CN.get(str(ident), name),
                     "frames": [frames[k] for k in sorted(
                         frames, key=lambda s: (not s.isdigit(), s))]})
    _cls_dmg_memo.update(key=stamp, sets=sets)
    return sets


def _dmg_build(log=None, stage=None) -> None:
    """构建伤害数字库：wz2nx 只转 BasicEff.img → Python 读 No* 子树 → PNG 缓存。

    中间产物 _src/（Effect 的 BasicEff 单 img，实测约 900 MB、十几秒）提取完
    即删，留在 .cache\\dmg\\ 的只有几 MB 的 PNG + sets.json。数字集判定：名字
    以 No 开头（或已知数字表）且 0-9 十个数字都能取到位图。"""
    eff = _dmg_effect_dir()
    if eff is None:
        raise CliError("找不到国服 Effect 数据（工作区不是国服官方客户端？）", 1)
    log = log or (lambda s: None)
    stage = stage or (lambda s: None)
    _need_tools()
    if DMG_DIR.exists():
        drop_dir(DMG_DIR)
    src = DMG_DIR / "_src"
    src.mkdir(parents=True, exist_ok=True)
    nx = None
    try:
        stage("转换 Effect/BasicEff.img（只这一个 img，几分钟）")
        _cn_wz2nx(_cn_workdir(eff.parent), "Effect/Effect_000.wz", str(src / "e.nx"),
                  [("_Canvas", "Effect/_Canvas/_Canvas_000.wz")], "", "BasicEff.img",
                  log)
        stage("提取伤害数字帧")
        nx = _Nx(src / "e.nx")
        basic = nx.find("BasicEff.img")
        if basic is None:
            raise CliError("BasicEff.img 不在转换产物里", 1)
        _, first, num, _, _ = nx.node(basic)
        sets = []
        for k in range(num):
            si = first + k
            nm, sf, sn, _, _ = nx.node(si)
            # 伤害数字集 = 名字以 No 开头（NoRed/NoCri/NoBlue…）或已知数字表；
            # BasicEff 里 JobChanged 之类普通特效也是 0..N 编号帧，不能只按编号认
            if not (nm.startswith("No") or nm in ("EffNumber", "AquaPointNumber")):
                continue
            digits = [nx.child(si, d) for d in "0123456789"]

            def frame_of(i: int):
                """节点 → 位图：直接是位图就取自己；是只包一张位图的文件夹
                （EffNumber/3/0 这种）就取里面那张。"""
                _, ff, fc, ft, _ = nx.node(i)
                if ft == 5:
                    return i
                bmps = [ff + j for j in range(fc) if nx.node(ff + j)[3] == 5]
                return bmps[0] if len(bmps) == 1 else None

            if any(d is None or frame_of(d) is None for d in digits):
                continue                      # 编号不像数字（防御：No 开头的别的特效）
            sdir = DMG_DIR / nm
            sdir.mkdir(parents=True, exist_ok=True)
            frames = []
            for j in range(sn):
                fi = sf + j
                fn, _, _, fty, _ = nx.node(fi)
                if not fn:
                    continue
                bi = fi if fty == 5 else frame_of(fi)
                if bi is None:
                    continue                  # 多帧文件夹等非数字内容，先不展开
                _, _, _, _, fv = nx.node(bi)
                org = nx.child(bi, "origin")
                ox, oy = nx.node(org)[4] if org is not None and nx.node(org)[3] == 4 \
                    else (0, 0)
                safe = fn.replace("/", "_")
                (sdir / f"{safe}.png").write_bytes(nx.png(fv))
                frames.append({"k": fn, "w": fv[1], "h": fv[2],
                               "ox": ox, "oy": oy,
                               "url": f"/preview/dmg/{nm}/{safe}.png"})
            sets.append({"id": nm, "cn": _DMG_CN.get(nm, ""), "frames": frames})
        if not sets:
            raise CliError("BasicEff.img 里没找到数字集（数据格式变了？）", 1)
        DMG_SETS.write_text(json.dumps(sets, ensure_ascii=False), encoding="utf-8")
        log(f"  伤害数字库：{len(sets)} 套，共 "
            f"{sum(len(s['frames']) for s in sets)} 帧")
    finally:
        if nx is not None:
            nx.close()          # mmap 不关，Windows 上 _src 没法 rename（drop_dir 会静默失败）
        drop_dir(src)


def c_dmg_sets(cls: bool = False) -> dict:
    """伤害数字集列表（WebUI 数字面板数据源）。"""
    if cls or (_cn_mode() is None and _cls_w_dir() is not None):
        sets = _cls_dmg_sets()
        if not sets:
            raise CliError("怀旧服 Effect/BasicEff 里没有数字集 —— 先点「转换怀旧服素材」", 1)
        return {"items": sets, "mode": "cls"}
    if not _dmg_ready():
        eff = _dmg_effect_dir()
        raise CliError("伤害数字库未建" + ("（点「⬇ 转换缺失数据」会自动建）"
                                        if eff else "（需要国服官方数据源）"), 1)
    return {"items": json.loads(DMG_SETS.read_text(encoding="utf-8")),
            "mode": "cn"}


def c_dmg_export_to(set_id: str, cls: bool = False) -> dict:
    """把一套伤害数字的全部 PNG + sets 说明导出到 .exports/dmg/。"""
    if cls or (_cn_mode() is None and _cls_w_dir() is not None):
        hit = next((s for s in _cls_dmg_sets() if s["id"] == set_id), None)
        if hit is None:
            raise CliError(f"没有这套数字：{set_id}", 1)
        outdir = EXPORTS / "dmg" / "cls" / set_id
        if outdir.exists():
            drop_dir(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        count = 0
        for fr in hit.get("frames") or []:
            qs = urllib.parse.parse_qs(
                urllib.parse.urlparse(str(fr.get("url") or "")).query)
            key = (qs.get("k") or [""])[0]
            src = _cls_frame_disk_hit(key)
            if src is None:
                continue
            safe = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff]+", "_", str(fr["k"]))
            (outdir / (safe + ".png")).write_bytes(src.read_bytes())
            count += 1
        (outdir / "manifest.json").write_text(
            json.dumps(hit, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"dir": str(outdir), "count": count}
    if not _dmg_ready():
        raise CliError("伤害数字库未建", 1)
    sets = json.loads(DMG_SETS.read_text(encoding="utf-8"))
    hit = next((s for s in sets if s["id"] == set_id), None)
    if hit is None:
        raise CliError(f"没有这套数字：{set_id}", 1)
    outdir = EXPORTS / "dmg" / set_id
    if outdir.exists():
        drop_dir(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    files = []
    for p in sorted((DMG_DIR / set_id).iterdir()):
        if p.is_file() and p.suffix == ".png":
            (outdir / p.name).write_bytes(p.read_bytes())
            files.append(p.name)
    (outdir / "manifest.json").write_text(
        json.dumps(hit, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"dir": str(outdir), "count": len(files)}


_FRAME_PIX: OrderedDict = OrderedDict()      # (ws, kind) -> (正向帧表, 镜像帧表)
_FRAME_PIX_CAP = 40                          # 最多缓存 40 种怪的解码帧（LRU）

# YOLO hit-effect pool: read target-layer frames from .exports/skill_hits.
# Decode lazily with a small LRU so export startup stays cheap.
_SKILL_HIT_PIX: OrderedDict = OrderedDict()
_SKILL_HIT_PIX_CAP = 32
_SKILL_HIT_POOL_CACHE: dict[str, dict] = {}


def _skill_hit_int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


_SKILL_JOB_LEVEL_RANGES = {
    "000": (1, 10),
    "100": (10, 30), "200": (10, 30), "300": (10, 30), "400": (10, 30), "500": (10, 30),
    "110": (30, 70), "120": (30, 70), "130": (30, 70),
    "210": (30, 70), "220": (30, 70), "230": (30, 70),
    "310": (30, 70), "320": (30, 70), "410": (30, 70), "420": (30, 70),
    "510": (30, 70), "520": (30, 70),
    "111": (70, 120), "121": (70, 120), "131": (70, 120),
    "211": (70, 120), "221": (70, 120), "231": (70, 120),
    "311": (70, 120), "321": (70, 120), "411": (70, 120), "421": (70, 120),
    "511": (70, 120), "521": (70, 120),
    "112": (120, 200), "122": (120, 200), "132": (120, 200),
    "212": (120, 200), "222": (120, 200), "232": (120, 200),
    "312": (120, 200), "322": (120, 200), "412": (120, 200), "422": (120, 200),
    "512": (120, 200), "522": (120, 200),
    "1100": (10, 30), "1200": (10, 30), "1300": (10, 30), "1400": (10, 30), "1500": (10, 30),
    "1110": (30, 70), "1210": (30, 70), "1310": (30, 70), "1410": (30, 70), "1510": (30, 70),
    "1111": (70, 120), "1211": (70, 120), "1311": (70, 120), "1411": (70, 120), "1511": (70, 120),
}


def _skill_job_level_range(job: str) -> tuple[int, int] | None:
    return _SKILL_JOB_LEVEL_RANGES.get(str(job or ""))


def _skill_hit_pool_for_range(pool: list[dict], lo: int, hi: int) -> list[dict]:
    """按职业适配等级筛命中特效；无重合时退回等级距离最近的一档。"""
    if not pool or lo <= 0 or hi <= 0:
        return pool
    ranged = [row for row in pool if row.get("job_lv_min") and row.get("job_lv_max")]
    if not ranged:
        return pool
    exact = [row for row in ranged
             if int(row["job_lv_min"]) <= hi and int(row["job_lv_max"]) >= lo]
    if exact:
        return exact

    def _dist(row: dict) -> int:
        a, b = int(row["job_lv_min"]), int(row["job_lv_max"])
        return max(0, a - hi, lo - b)

    best = min(_dist(row) for row in ranged)
    return [row for row in ranged if _dist(row) == best]


def _map_mob_level_range(mj: dict) -> tuple[int, int] | None:
    st = _mob_stat_table()
    levels = []
    for life in mj.get("life") or []:
        if life.get("type") != "m":
            continue
        kind = str(life.get("id") or "").lstrip("0")
        lv = (st.get(kind) or [0])[0]
        if lv > 0:
            levels.append(lv)
    return (min(levels), max(levels)) if levels else None


def _skill_hit_level_info(man: dict) -> tuple[int, str]:
    """Return an explicit level when available, else an order-based fallback."""
    req_level = _skill_hit_int(man.get("req_level"))
    if req_level > 0:
        return req_level, "req_level"
    max_level = _skill_hit_int(man.get("level"))
    if max_level > 0:
        return max_level, "max_level"
    return 0, "skill_order"


# 经典低阶技能：客户端视觉数据没有等级字段时，这些常见技能应比冷门高阶技能
# 明显更常出现。多帧技能仍只按技能抽一次，不会因为帧多获得额外概率。
_SKILL_HIT_CLASSIC_WEIGHTS = {
    "80003294": 3.0,             # 魔法双击
    "80001661": 3.0,             # 魔法双击（旧资源变体）
    "1001005": 2.0,              # 群体攻击
    "2001008": 2.0,              # 魔法弹
}


def _skill_hit_weights(pool: list[dict]) -> None:
    """Weight lower skills higher without letting frame count amplify a skill.

    Skill-level metadata takes precedence. ChinaMS's visual Skill.nx currently
    omits level/reqLevel nodes, so unknown skills fall back to job-volume and
    skill-id order: earlier skills get weights from 1.0 down to 0.2.
    """
    fallback = sorted({
        (str(row.get("job") or ""), str(row.get("skill") or ""))
        for row in pool if row.get("level_source") == "skill_order"
    }, key=lambda key: (_skill_hit_int(key[0]), _skill_hit_int(key[1]), key[0], key[1]))
    fallback_weight: dict[tuple[str, str], float] = {}
    if fallback:
        denom = max(1, len(fallback) - 1)
        for rank, key in enumerate(fallback):
            fallback_weight[key] = 1.0 - 0.8 * rank / denom
    for row in pool:
        source = str(row.get("level_source") or "skill_order")
        level = _skill_hit_int(row.get("level"))
        if source in ("req_level", "max_level", "job_range") and level > 0:
            row["weight"] = 1.0 / math.sqrt(level)
        else:
            key = (str(row.get("job") or ""), str(row.get("skill") or ""))
            row["weight"] = fallback_weight.get(key, 1.0)
        classic = _SKILL_HIT_CLASSIC_WEIGHTS.get(str(row.get("skill") or ""), 0.0)
        if classic:
            row["weight"] = max(row["weight"], classic)


def _cls_skill_hit_pool_load(force: bool = False) -> list[dict]:
    """直接读怀旧服技能素材里的 target 层，不依赖先把技能导出到磁盘。"""
    catalog = _cls_asset_catalog()
    stamp = str(catalog.get("stamp") or "")
    sig = (stamp, CLS_FRAME_VER)
    cached = _SKILL_HIT_POOL_CACHE.get("cls")
    if not force and cached and cached.get("sig") == sig:
        return cached["pool"]

    pool: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()
    groups = ((catalog.get("assets") or {}).get("skill") or {})
    for job, items in groups.items():
        jr = _skill_job_level_range(str(job))
        for sid, ent in items.items():
            d = _cls_detail_cache_read("skill", str(job), str(sid), stamp)
            if not d:
                continue
            skill_name = str(d.get("name") or ent.get("name") or "")
            seqs = d.get("seqs") or []
            has_hit = any(_skill_seq_attack_kind(str(q.get("name") or "")) == "hit"
                          for q in seqs)
            for qi, seq in enumerate(seqs):
                sname = str(seq.get("name") or f"seq{qi}")
                attack_kind = _skill_seq_attack_kind(sname)
                if not attack_kind or (attack_kind == "mob" and not has_hit):
                    continue
                layer = seq.get("layer") or _skill_seq_layer(sname).get("layer")
                if layer != "target":
                    continue
                for fi, fr in enumerate(seq.get("frames") or []):
                    key = str(fr.get("key") or fr.get("img_key") or "")
                    if not key:
                        continue
                    img = str(fr.get("file") or fr.get("rel") or f"{fi}.png")
                    dedup = (str(job), str(sid), img, sname)
                    if dedup in seen:
                        continue
                    p = _cls_frame_disk_hit(key)
                    if p is None:
                        im = _cls_frame_image(key)
                        if im is None:
                            continue
                        p = _cls_frame_cache_file(key)
                        p.parent.mkdir(parents=True, exist_ok=True)
                        tmp = p.with_suffix(f".{os.getpid()}.tmp")
                        im.save(tmp, format="PNG", compress_level=1)
                        os.replace(tmp, p)
                    w = max(1, int(fr.get("w") or 1))
                    h = max(1, int(fr.get("h") or 1))
                    ax, ay = fr.get("ax"), fr.get("ay")
                    if not ax and not ay:
                        ax, ay = w / 2, h / 2
                    seen.add(dedup)
                    pool.append({
                        "path": str(p), "job": str(job), "skill": str(sid),
                        "skill_name": skill_name, "seq": sname, "frame": fi,
                        "attack_kind": attack_kind,
                        "level": jr[0] if jr else 0,
                        "level_source": "job_range" if jr else "skill_order",
                        "job_lv_min": jr[0] if jr else 0,
                        "job_lv_max": jr[1] if jr else 0,
                        "w": w, "h": h, "ax": float(ax), "ay": float(ay),
                    })
    _skill_hit_weights(pool)
    _SKILL_HIT_POOL_CACHE["cls"] = {"sig": sig, "pool": pool}
    return pool


def _skill_hit_pool_load(force: bool = False, cls: bool = False) -> list[dict]:
    """Collect target-layer frames and assign one low-level-biased weight per skill."""
    if cls:
        return _cls_skill_hit_pool_load(force=force)
    roots = [EXPORTS / "skill_hits", EXPORTS / "skills"]
    manifests: list[Path] = []
    for root in roots:
        if root.exists():
            manifests.extend(sorted(root.glob("*/*/manifest.json")))
    sig = tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in manifests)
    cached = _SKILL_HIT_POOL_CACHE.get("modern")
    if not force and cached and cached.get("sig") == sig:
        return cached["pool"]
    pool: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()
    for mf in manifests:
        try:
            man = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        job = str(man.get("job") or mf.parent.parent.name)
        sid = str(man.get("id") or mf.parent.name)
        skill_name = str(man.get("name") or "")
        level, level_source = _skill_hit_level_info(man)
        jr = _skill_job_level_range(job)
        seqs = man.get("seqs") or []
        has_hit = any(_skill_seq_attack_kind(str(q.get("name") or "")) == "hit"
                      for q in seqs)
        for qi, seq in enumerate(seqs):
            layer = seq.get("layer")
            if not layer:
                layer = _skill_seq_layer(str(seq.get("name") or ""))["layer"]
            if layer != "target":
                continue
            sname = str(seq.get("name") or f"seq{qi}")
            attack_kind = _skill_seq_attack_kind(sname)
            if not attack_kind or (attack_kind == "mob" and not has_hit):
                continue
            for fi, fr in enumerate(seq.get("frames") or []):
                img = str(fr.get("img") or "")
                key = (job, sid, img, sname)
                if not img or key in seen:
                    continue
                p = mf.parent / img
                if not p.is_file():
                    continue
                w = max(1, int(fr.get("w") or 1))
                h = max(1, int(fr.get("h") or 1))
                ax, ay = fr.get("ax"), fr.get("ay")
                if not ax and not ay:
                    ax, ay = w / 2, h / 2
                ax, ay = float(ax), float(ay)
                seen.add(key)
                pool.append({"path": str(p), "job": job, "skill": sid,
                             "skill_name": skill_name,
                             "seq": sname, "frame": fi,
                             "attack_kind": attack_kind,
                             "level": level, "level_source": level_source,
                             "job_lv_min": jr[0] if jr else 0,
                             "job_lv_max": jr[1] if jr else 0,
                             "w": w, "h": h, "ax": ax, "ay": ay})
    _skill_hit_weights(pool)
    _SKILL_HIT_POOL_CACHE["modern"] = {"sig": sig, "pool": pool}
    return pool

def _skill_hit_pix(path: str):
    from PIL import Image
    with _MEMO_LOCK:
        hit = _SKILL_HIT_PIX.get(path)
        if hit is not None:
            _SKILL_HIT_PIX.move_to_end(path)
            return hit
    img = Image.open(path).convert("RGBA")
    with _MEMO_LOCK:
        _SKILL_HIT_PIX[path] = img
        while len(_SKILL_HIT_PIX) > _SKILL_HIT_PIX_CAP:
            _SKILL_HIT_PIX.popitem(last=False)
    return img


def _overlay_skill_hits(im, places: list[dict], seed: str, pool: list[dict]) -> None:
    """Sample a skill by level weight, then one frame from that skill."""
    from PIL import Image
    if not pool or not places:
        return
    rng = random.Random(seed)
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS",
                       getattr(Image, "LANCZOS", 3))
    def _index(rows: list[dict]):
        by_skill: dict[tuple[str, str], list[dict]] = {}
        for row in rows:
            by_skill.setdefault(
                (str(row.get("job") or ""), str(row.get("skill") or "")), []).append(row)
        keys = list(by_skill)
        weights = [max(1e-9, float(by_skill[key][0].get("weight") or 1.0))
                   for key in keys]
        return by_skill, keys, weights

    default_index = _index(pool)
    by_level: dict[int, tuple] = {}
    for place in places:
        lv = _skill_hit_int(place.get("level"))
        if lv > 0:
            if lv not in by_level:
                by_level[lv] = _index(_skill_hit_pool_for_range(pool, lv, lv))
            by_skill, skill_keys, skill_weights = by_level[lv]
        else:
            by_skill, skill_keys, skill_weights = default_index
        if not skill_keys:
            continue
        chosen = rng.choices(skill_keys, weights=skill_weights, k=1)[0]
        pick = rng.choice(by_skill[chosen])
        try:
            src = _skill_hit_pix(pick["path"])
        except Exception:
            continue
        side = max(pick["w"], pick["h"], src.width, src.height, 1)
        scale = max(0.12, min(1.5, max(place["w"], place["h"], 1) * 2.0 / side))
        sw, sh = max(1, round(src.width * scale)), max(1, round(src.height * scale))
        fx = src.resize((sw, sh), resample) if (sw, sh) != src.size else src
        cx = place["x"] + place["w"] / 2
        cy = place["y"] + place["h"] * 0.45
        im.alpha_composite(fx, (round(cx - pick["ax"] * scale),
                                round(cy - pick["ay"] * scale)))
        place.update(skill=pick.get("skill") or "",
                     skill_job=pick.get("job") or "",
                     skill_name=pick.get("skill_name") or "",
                     skill_level=pick.get("level") or 0,
                     skill_level_source=pick.get("level_source") or "")


def _mob_frame_pix(ws: Path, kind: str, cls: bool = False) -> tuple:
    """一种怪的全部动画帧解码成 PIL（正向 + 左右镜像），LRU 缓存。

    YOLO 批量合成里这层原来每窗口、每种怪都要重新 rglob + 解码几十张 PNG，
    是导出最大的单一热点（2026-11-17 并行化前置优化）。帧是只读共享的，
    alpha_composite 并发读同一张图安全。"""
    from PIL import Image
    key = (str(ws), str(kind), bool(cls))
    with _MEMO_LOCK:
        hit = _FRAME_PIX.get(key)
        if hit is not None:
            _FRAME_PIX.move_to_end(key)
            return hit
    ka: dict = {}
    kf: dict = {}
    for act, frs in _mob_anim_frames(ws, kind, cls=cls).items():
        for pick, w, h, ox, oy in frs:
            img = Image.open(pick).convert("RGBA")
            ka.setdefault(act, []).append((img, ox, oy))
            kf.setdefault(act, []).append(
                (img.transpose(Image.FLIP_LEFT_RIGHT), img.width - ox, oy))
    with _MEMO_LOCK:
        _FRAME_PIX[key] = (ka, kf)
        while len(_FRAME_PIX) > _FRAME_PIX_CAP:
            _FRAME_PIX.popitem(last=False)
    return ka, kf


def _composite_mobs(ws: Path, outdir: Path | None, mj: dict, base_png, seed: str,
                    density: int = 1, no_bg: bool = False,
                    skill_hits: bool = False, hit_pool: list[dict] | None = None,
                    cls: bool = False):
    """把这张图的怪随机贴到地面上，产出 preview_mobs.png（脚底落在 foothold 地面）。

    base_png 可以是路径，也可以直接是 PIL Image（YOLO 训练集批量合成用：
    outdir=None 时不落盘，原地合成后把 Image 返回，省掉每批一次的几十 MB 写盘）。

    返回 (png路径, 摆放列表)：places 每项 {kind, x, y, w, h} 是该怪在预览图上的
    精确像素框（x,y=左上角）。

    大 BOSS（tier=big）一律不参与合成（只刷大 BOSS 的图会得到空结果），
    高阶 BOSS / 普通怪照常出现。

    每个怪在「随机游走区间」内取随机 x：优先用 life 自带 rx0~rx1（客户端巡逻区间），
    没有就按图宽 ±8% 兜底；y 由 foothold 段线性插值得出（同一段里取离出生地面最近
    的，保证贴地不悬空），落点悬空时退回出生点附近。动作状态也随机：按 ACT_WEIGHTS
    加权抽动作（站/走/飞多、攻击次之、受击/死亡/跳跃少），动作内随机抽帧，所有怪
    50% 随机镜像朝向，随机结果按 seed 稳定（同 seed 同布局）。每个刷怪点的怪物
    种类固定为该 life 节点的 id，不跨种类随机，避免底层的怪跑到上层平台。
    """
    from PIL import Image
    life = [l for l in mj.get("life", []) if l.get("type") == "m"]
    if life:
        if cls:
            try:
                meta = {str(m.get("id") or "").lstrip("0"): m
                        for m in c_cls_assets("mob", "").get("items") or []}
            except Exception:                  # noqa: BLE001
                meta = {}
        else:
            mobnx = _nx_dir() / "Mob.nx"
            meta = {m["id"]: m for m in mob_meta(mobnx)} if mobnx.exists() else {}
        life = [l for l in life
                if meta.get(str(l.get("id", "")).lstrip("0"), {})
                .get("tier", "normal") != "big"]
    if not life:
        base = base_png if outdir is None else None
        return base, []
    R = _render_mod()
    minx, miny, bw, bh = R.map_bounds(mj)
    minx -= 40; miny -= 40; bw += 80; bh += 80
    s = 1.0                  # 渲染改成 1:1（真实尺寸），不再缩到 1600 宽
    frames = {}          # kind -> {action: [(img, ox, oy), ...]}（已解码，LRU 缓存）
    frames_flip = {}
    for k in sorted({str(l.get("id", "")).lstrip("0") for l in life}):
        ka, kf = _mob_frame_pix(ws, k, cls=cls)
        if ka:
            frames[k] = ka
            frames_flip[k] = kf
    if not frames:
        return (base_png if outdir is None else None), []
    im = (base_png if isinstance(base_png, Image.Image)
          else Image.open(base_png).convert("RGBA"))
    rng = random.Random(f"{seed}:d{density}")
    hit_pool = hit_pool if skill_hits else None
    if hit_pool:
        lv_range = _map_mob_level_range(mj)
        if lv_range:
            hit_pool = _skill_hit_pool_for_range(hit_pool, lv_range[0], lv_range[1])
    hitrng = random.Random(f"{seed}:hitrng") if hit_pool else None
    hit_places: list[dict] = []
    mob_levels: dict[str, int] = {}
    if hit_pool:
        st = _mob_stat_table()
        mob_levels = {k: _skill_hit_int((st.get(k) or [0])[0]) for k in frames}
    fhs = [(float(f["x1"]), float(f["y1"]), float(f["x2"]), float(f["y2"]))
           for f in mj.get("foothold", [])]
    places = []                          # 摆放记录（每只怪的像素框）

    def _ground(x: float, y_ref: float) -> float | None:
        """x 处的地面 y：含 x 的 foothold 段里取离 y_ref 最近的一条（线性插值）。"""
        best_d = None
        best_y = None
        for x1, y1, x2, y2 in fhs:
            lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
            if hi > lo and lo <= x <= hi:
                y = y1 + (y2 - y1) * (x - x1) / (x2 - x1)
                d = abs(y - y_ref)
                if best_d is None or d < best_d:
                    best_d, best_y = d, y
        return best_y

    for l in life:
        kind = str(l.get("id", "")).lstrip("0")
        if kind not in frames:
            continue
        bx = float(l.get("x", 0))
        # 客户端同款落地：life 的 y 只是参考点，真正站的是 cy（所站 foothold 的 y）
        base_y = float(l.get("cy", l.get("y", 0))) if l.get("fh") else float(l.get("y", 0))
        # 随机游走区间：客户端 rx0~rx1（巡逻范围），缺省按图宽 ±8% 兜底
        rx0, rx1 = l.get("rx0"), l.get("rx1")
        if rx0 is not None and rx1 is not None and float(rx1) > float(rx0):
            lo, hi = float(rx0), float(rx1)
        else:
            spread = max(120.0, bw * 0.08)
            lo, hi = bx - spread, bx + spread
        for _ in range(max(1, density)):
            # 所有怪都可能随机镜像朝向
            flip = rng.random() < 0.5
            anim = frames_flip[kind] if flip else frames[kind]
            # 随机动作状态：按 ACT_WEIGHTS 加权抽（站/走/飞多，攻击次之，
            # 受击/死亡/跳跃少），再在动作里随机抽一帧
            acts = list(anim)
            want_hit = bool(hit_pool and hitrng.random() < 0.45)
            hit_acts = [a for a in acts if a.lower().startswith("hit")] if want_hit else []
            if hit_acts:
                act = sorted(hit_acts, key=lambda a: (a != "hit", a))[0]
            else:
                tot = sum(_act_weight(a) for a in acts)
                r = rng.random() * tot
                act = acts[-1]
                for a in acts:
                    r -= _act_weight(a)
                    if r <= 0:
                        act = a
                        break
            img, ox, oy = rng.choice(anim[act])
            x = rng.uniform(lo, hi)
            gy = _ground(x, base_y)
            if gy is None:            # 落点下面没有地面（悬崖外）→ 退回出生点附近
                x = bx + rng.uniform(-15, 15)
                gy = _ground(x, base_y)
                if gy is None:
                    gy = base_y
            px = (x - minx) * s - ox
            py = (gy - miny) * s - oy
            im.alpha_composite(img, (round(px), round(py)))
            place = {"kind": kind, "state": act, "hit": bool(want_hit),
                     "x": round(px), "y": round(py),
                     "w": img.width, "h": img.height,
                     "level": mob_levels.get(kind, 0)}
            places.append(place)
            if want_hit:
                hit_places.append(place)
    if hit_places:
        _overlay_skill_hits(im, hit_places, f"{seed}:skillhits", hit_pool)
    if outdir is None:                     # YOLO 批量合成：不落盘，直接返回图
        return im, places
    out = outdir / ("preview_mobs_nobg.png" if no_bg else "preview_mobs.png")
    (im if no_bg else im.convert("RGB")).save(out)   # no_bg 保留透明通道
    return out, places


def _composite_drops(outdir: Path | None, mj: dict, base_png, seed: str,
                     no_bg: bool = False, mob_places: list[dict] | None = None,
                     pile_drops: bool = False):
    """在合成图（通常已带怪）上再撒一层**关联掉落物**。

    规则（挂机训练数据的真实性要求）：
    - 只掉**本图 life 里有的怪**能掉的东西（vendor/drops.json，服务端掉落表），
      绝不出现这张图不可能掉的道具；
    - 掉落点跟着对应怪的巡逻区间（rx0~rx1）走——怪在哪刷，东西掉在哪，
      foothold 落地不悬空；
    - 每个刷怪点 55% 概率有一堆（挂机一段时间后的地面状态），每堆 =
      0~1 个金币（80%，金额优先取掉落表 i=0 条目的 q 区间真源，
      没条目的怪按等级估算——低级图只出铜板）+ 1~3 件道具
      （按 chance 加权抽，图标缺的跳过）；
      金币档位按客户端 MapDrops 规则（>49 金 / >99 捆 / >999 袋）选贴图。
    - 开启 pile_drops 时，再按 mob_places 在部分怪物脚下叠 4~12 件密集掉落，
      专门模拟挂机时掉落物压住怪物脚底、遮挡下半身导致漏检的场景。
      掉落仍只取当前地图真实可掉道具，框标注保留怪物本体与每件掉落。
    返回 (out_png, places)；places 是每件掉落的像素框（YOLO 标注直接用）。
    """
    from PIL import Image
    life = [l for l in mj.get("life", []) if l.get("type") == "m"]
    if not life or not CLS_ICONS.is_dir():
        return (base_png if outdir is None else None), []
    drops = _drops()
    rng = random.Random(f"{seed}:drops")
    im = (base_png if isinstance(base_png, Image.Image)
          else Image.open(base_png).convert("RGBA"))
    minx = miny = None
    # 与渲染一致的画布原点：读预览旁的 .meta 太绕，直接用 map_bounds+pad 重算
    R = _render_mod()
    bx, by, bw, bh = R.map_bounds(mj)
    minx, miny = bx - 40, by - 40
    fhs = [(float(f["x1"]), float(f["y1"]), float(f["x2"]), float(f["y2"]))
           for f in mj.get("foothold", [])]

    def _ground(x: float, y_ref: float) -> float | None:
        best_d = best_y = None
        for x1, y1, x2, y2 in fhs:
            lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
            if hi > lo and lo <= x <= hi:
                y = y1 + (y2 - y1) * (x - x1) / (x2 - x1)
                d = abs(y - y_ref)
                if best_d is None or d < best_d:
                    best_d, best_y = d, y
        return best_y

    meso_tiers = [0, 1, 2, 3]
    # mobid → 金币金额 [min,max]（drops.json 里 i=0 条目的 q 区间，服务端真源）
    meso_q = {m: e["q"] for m, tab in drops.items() for e in tab
              if e.get("i") == 0 and len(e.get("q") or []) == 2}
    icon_cache: dict[int, Image.Image] = {}
    places: list[dict] = []
    taken: list[tuple[float, float, float]] = []   # (x0, x1, gy) 已占的地面区间（世界坐标）

    def _free_x(x: float, base_y: float, gy0: float, w: float,
                lo: float, hi: float) -> float:
        """同排（地面 y 相差 <24px）掉落不重叠：碰撞判定取**候选 x 处的实际地面**
        （堆锚点在悬崖边时，挪几步就可能掉到下层平台，拿锚点行判会漏）。被占就
        跳到占位区间外侧；**方向粘滞**——首次撞占位时按就近一侧定方向，之后一直
        往同侧推进（否则跳过 A 撞上紧挨的 B 后又会按 B 中心判向弹回来，来回震荡）；
        出巡逻区间换向一次，再出界就原样放下。"""
        half = w / 2
        x = min(max(x, lo + half), hi - half)

        def _hit(v: float, gy: float):
            return next((t for t in taken
                         if abs(t[2] - gy) < 24
                         and v - half < t[1] + 4 and t[0] - 4 < v + half), None)

        gy = _ground(x, base_y) or gy0
        h0 = _hit(x, gy)
        if h0 is None:
            return x
        d = 1 if x >= (h0[0] + h0[1]) / 2 else -1      # 就近一侧
        for _ in range(len(taken) + 2):
            cand = h0[1] + half + 8 if d == 1 else h0[0] - half - 8
            if not (lo + half <= cand <= hi - half):
                d = -d                                  # 出界换向
                cand = h0[1] + half + 8 if d == 1 else h0[0] - half - 8
                if not (lo + half <= cand <= hi - half):
                    return x                            # 两侧都出界：原地放下
            x = cand
            gy = _ground(x, base_y) or gy0
            h0 = _hit(x, gy)
            if h0 is None:
                return x
        return x

    def _icon(itemid: int) -> Image.Image | None:
        if itemid not in icon_cache:
            p = CLS_ICONS / f"{itemid:08d}.png"
            icon_cache[itemid] = Image.open(p).convert("RGBA") if p.is_file() else None
        return icon_cache[itemid]

    def _coin_icon(mob: int) -> tuple[Image.Image, int] | None:
        if not meso_tiers:
            return None
        mq = meso_q.get(mob)
        if mq:
            amount = rng.randint(max(1, int(mq[0])), int(mq[1]))
        else:
            lv = (_mob_stat_table().get(mob) or [1])[0] or 1
            amount = max(1, round(lv * rng.uniform(2.0, 6.0)))
        tier = 3 if amount > 999 else 2 if amount > 99 else 1 if amount > 49 else 0
        fr = rng.randrange(4)
        p = CLS_ICONS / f"meso_{tier}_{fr}.png"
        img = Image.open(p).convert("RGBA") if p.is_file() else None
        return (img, tier) if img is not None else None

    def _pick_item(items: list[dict]) -> dict | None:
        if not items:
            return None
        tot = sum(e["c"] for e in items) or 1
        r = rng.random() * tot
        for e in items:
            r -= e["c"]
            if r <= 0:
                return e
        return items[-1]

    def _place(img: Image.Image, x: float, gy: float, itemid: int,
               pile: bool = False, pile_mob: str = ""):
        px = round(x - minx - img.width / 2)
        py = round(gy - miny - img.height)
        im.alpha_composite(img, (px, py))
        taken.append((x - img.width / 2, x + img.width / 2, gy))
        places.append({"item": itemid, "x": px, "y": py,
                       "w": img.width, "h": img.height,
                       "pile": pile, "pile_mob": pile_mob})

    for l in life:
        mob = int(str(l.get("id", "")).lstrip("0") or 0)
        table = drops.get(mob)
        if not table or rng.random() > 0.55:
            continue
        items = [e for e in table
                 if e["i"] and (CLS_ICONS / f"{e['i']:08d}.png").is_file()]
        bx0 = float(l.get("x", 0))
        # y 取出生参考、fh 指向的地面 y（cy 键可能存在但值 None，判空同 life_points）
        base_y = (float(l["cy"]) if l.get("fh") and l.get("cy") is not None
                  else float(l.get("y") or 0))
        rx0, rx1 = l.get("rx0"), l.get("rx1")
        if rx0 is not None and rx1 is not None and float(rx1) > float(rx0):
            lo, hi = float(rx0), float(rx1)
        else:
            lo, hi = bx0 - 120, bx0 + 120
        cx = rng.uniform(lo, hi)
        gy0 = _ground(cx, base_y) or base_y
        # 金币（80%）：金额**优先用掉落表金币条目（i=0，q=[min,max] 服务端真源）**；
        # 没条目的怪按等级估算（服务端掉落表只给 513/949 只怪记了金币区间，
        # 经典怪普遍没记——真机里它们也掉几个铜板）。等级估算封顶低级图
        # 只出铜板，绝不会再像旧随机逻辑摇出钱袋子。
        if rng.random() < 0.8:
            got = _coin_icon(mob)
            if got is not None:
                coin, tier = got
                x = _free_x(cx + rng.uniform(-14, 14), base_y, gy0, coin.width, lo, hi)
                gy = _ground(x, base_y) or gy0
                _place(coin, x, gy, -tier - 1)
        if not items:
            continue
        # 道具 1~3 件（chance 加权），同排已占就自动挪开
        for _ in range(rng.randint(1, 3)):
            e = _pick_item(items)
            if e is None:
                continue
            ic = _icon(e["i"])
            if ic is None:
                continue
            x = _free_x(cx + rng.uniform(-36, 36), base_y, gy0, ic.width, lo, hi)
            gy = _ground(x, base_y)
            if gy is None:
                gy = gy0
            _place(ic, x, gy, e["i"])
    if pile_drops and mob_places:
        # 挂机画面常见状态：怪物脚下压着一小堆刚掉的金币和道具，允许互相重叠。
        # 坐标从 already-composited mob_places 反推回世界坐标，保证紧贴脚底。
        budget = 48
        for mp in mob_places:
            if budget <= 0 or rng.random() > 0.65:
                continue
            kind = str(mp.get("kind") or "")
            mob = int(kind)
            table = drops.get(mob) or []
            items = [e for e in table
                     if e["i"] and (CLS_ICONS / f"{e['i']:08d}.png").is_file()]
            if not items:
                continue
            foot_x = float(mp.get("x") or 0) + minx + float(mp.get("w") or 0) / 2
            foot_y = float(mp.get("y") or 0) + float(mp.get("h") or 0) + miny
            gy_anchor = _ground(foot_x, foot_y) or foot_y
            spread = max(18.0, float(mp.get("w") or 20) * 0.55)
            for _ in range(min(budget, rng.randint(4, 12))):
                if rng.random() < 0.25:
                    got = _coin_icon(mob)
                    ic, tier = got if got is not None else (None, 0)
                    itemid = -tier - 1
                else:
                    e = _pick_item(items)
                    ic = _icon(e["i"]) if e else None
                    itemid = int(e["i"]) if e else 0
                if ic is None:
                    continue
                x = foot_x + rng.uniform(-spread, spread)
                gy = _ground(x, foot_y) or gy_anchor
                # 轻微上下错层，但底边始终贴着脚底附近的地面
                px = round(x - minx - ic.width / 2)
                py = round(gy - miny - ic.height + rng.randint(-4, 2))
                im.alpha_composite(ic, (px, py))
                places.append({"item": itemid, "x": px, "y": py,
                               "w": ic.width, "h": ic.height,
                               "pile": True, "pile_mob": kind})
                budget -= 1
    if not places:
        return im, []
    if outdir is None:
        return im, places
    out = outdir / ("preview_drops_nobg.png" if no_bg else "preview_drops.png")
    (im if no_bg else im.convert("RGB")).save(out)
    return out, places


# ── 随机玩家（页面「显示玩家」叠加层 + 导出合成）────────────────────────────
# 外观/名字一套生成器，两种展示共用：页面叠加层用 /api/char/players 的
# 随机批（前端随机摆放），导出合成用 seed 稳定的同款规则。

PLAYER_NAME_PRE = ["勇敢的", "可爱的", "神秘的", "孤独的", "暴走的", "摸鱼的",
                   "爆肝的", "无敌的", "快乐的", "温柔的", "飞快的", "认真的"]
PLAYER_NAME_SUF = ["蘑菇仔", "小射手", "战士", "小法师", "飞侠", "海盗",
                   "冒险家", "枫叶仔", "小萌新", "弓箭手"]
# 肤色加权：Light 最常见，Tan/Dark 次之，特殊肤色稀有
PLAYER_SKINS = [(0, 6), (1, 3), (2, 2), (3, 1), (9, 1), (10, 1)]
# 各装备槽的穿戴概率（武器大件/帽子/披风等随机有或没有，光板也真实）
PLAYER_LOOK_P = {"cap": 0.35, "coat": 0.75, "pants": 0.65, "longcoat": 0.12,
                 "shoes": 0.9, "glove": 0.3, "cape": 0.25, "shield": 0.18,
                 "weapon": 0.75}
_PLAYER_POOL_LOCK = threading.Lock()
_PLAYER_POOL: dict[str, list] = {}


def _player_pool(cat: str) -> list:
    """部位素材全表（带缓存；没转 Character.nx 等异常时给空表）。"""
    with _PLAYER_POOL_LOCK:
        if cat not in _PLAYER_POOL:
            try:
                _PLAYER_POOL[cat] = c_char_parts(cat)["items"]
            except Exception:                  # noqa: BLE001
                _PLAYER_POOL[cat] = []
        return _PLAYER_POOL[cat]


def _rand_player_look(rng: random.Random) -> dict:
    """随机外观 + 随机名字。返回 {spec, name}；spec 键 = _char_spec 认的那套。"""
    tot = sum(w for _, w in PLAYER_SKINS)
    r = rng.random() * tot
    skin = PLAYER_SKINS[-1][0]
    for s, w in PLAYER_SKINS:
        r -= w
        if r <= 0:
            skin = s
            break
    spec = {"skin": skin}
    for cat in CHAR_SLOTS:
        pool = _player_pool(cat)
        if cat in ("hair", "face"):
            spec[cat] = rng.choice(pool)["id"] if pool else ""
        else:
            spec[cat] = rng.choice(pool)["id"] if pool and rng.random() < PLAYER_LOOK_P[cat] else ""
    if spec["longcoat"]:                       # 套服盖住上衣+裤裙（_char_spec 同款规则）
        spec["coat"] = ""
        spec["pants"] = ""
    return {"spec": spec, "name": rng.choice(PLAYER_NAME_PRE) + rng.choice(PLAYER_NAME_SUF)}


def _player_stand(spec: dict, rng: random.Random | None = None) -> dict | None:
    """渲染一套选装的 stand1 帧，随机挑一帧返回 {path, w, h, ox, oy}。

    c_char_render 结果按选装哈希落 .cache/char/<key>/（多玩家/多张图复用）。
    """
    res = c_char_render({**spec, "actions": ["stand1"]})
    frs = [f for f in res.get("frames", []) if f.get("action") == "stand1"]
    if not frs:
        return None
    fr = rng.choice(frs) if rng else frs[0]
    return {"path": Path(res["dir"]) / f"f_{fr['action']}_{fr['frame']}.png",
            "url": fr["url"], "w": fr["w"], "h": fr["h"], "ox": fr["ox"], "oy": fr["oy"]}


def c_char_players() -> dict:
    """一批随机玩家（页面「显示玩家」叠加层用）：8 个外观 + 名字 + 站立帧。"""
    _need_ws()
    rng = random.Random(random.randrange(1 << 30))
    out = []
    for _ in range(8):
        look = _rand_player_look(rng)
        try:
            fr = _player_stand(look["spec"])
        except CliError:
            fr = None
        if fr is None:
            continue
        out.append({"name": look["name"],
                    "spec": {k: v for k, v in look["spec"].items() if v},
                    # path 是本地磁盘路径（合成内部用），不发给前端
                    "frame": {k: v for k, v in fr.items() if k != "path"}})
    if not out:
        raise CliError("随机玩家生成失败：先转换 Character.nx（人物素材页签能用就行）", 1)
    return {"players": out}


def _composite_players(outdir: Path | None, mj: dict, base_png, seed: str,
                       no_bg: bool = False, pool: list | None = None,
                       pets: bool = False, pet_pool: list | None = None,
                       player_range: tuple[int, int] | None = None,
                       with_pet_boxes: bool = False):
    """把 0~5 个随机玩家贴到地面上，产出 preview_players.png。

    外观/名字/站位全部由 seed 决定（同 seed 同布局，与 _composite_mobs 同款）：
    随机外观（肤色/发型/脸型/装备穿戴概率）+ 随机名字，随机 foothold 段内随机
    x 落地，50% 随机镜像；名字画在脚底正下方（客户端 Char.cpp:68
    namelabel.draw(absp+(0,-4))、字形向下展开 → 名字落在角色脚下），带
    NAMETAG 黑 60% 半透明圆角背板（GraphicsGL.cpp:976）、白字居中。
    返回 (png路径, places)，places 带名字与像素框。

    pool（2026-11-18）：建库阶段预渲染好的外观池，导出时传入 → 每窗口只读
    现成 PNG，跳过 nxchar dump（单窗口 888ms → ~1ms）。pool=None 时自动探测，
    没建好就回退到原来的「每窗口现渲一套」，页面叠加层不受影响。

     pets=True (2026-12-12): YOLO only. Each window gets 0-10 random players
     when player_range=(0, 10) is passed, and each player carries 1-3 random
     pets from .exports/pets. Pets use a separate rng. They draw after all
     players as part of the player's appearance.


    ⚠ seed 语义：池模式相对「池化之前」的旧导出是有意的变化——外观从
    「按窗口 seed 现生成」变成「按 seed 从固定池里挑」。选池用独立 rng，
    主 rng 只消耗在玩家数/镜像/站位上，所以同 seed 的玩家数不变、池大小
    或池内容调整也不会让站位漂移，并行与串行仍一致；但站位/画面与旧无池
    导出同 seed 不再逐像素相同（rng 消耗序列不同）。已导出的旧数据集不受影响。
    """
    from PIL import Image, ImageDraw, ImageFont
    if pool is None:
        pool = _player_pool_load()
    fhs = [(float(f["x1"]), float(f["y1"]), float(f["x2"]), float(f["y2"]))
           for f in mj.get("foothold", [])]
    if not fhs:
        base = base_png if outdir is None else None
        return (base, [], []) if with_pet_boxes else (base, [])
    R = _render_mod()
    bx, by, bw, bh = R.map_bounds(mj)
    minx, miny = bx - 40, by - 40
    im = (base_png if isinstance(base_png, Image.Image)
          else Image.open(base_png).convert("RGBA"))
    rng = random.Random(f"{seed}:players")
    # 池模式：选哪套/哪帧交给独立 rng，主 rng 的消耗序列只由玩家数与站位
    # 决定 → 池大小/池内容变了也不会让同 seed 的框漂移；无池旧路径不变。
    look_rng = random.Random(f"{seed}:players:look") if pool else None
    pet_rng = random.Random(f"{seed}:players:pets") if pets else None
    if pets and pet_pool is None:
        pet_pool = _yolo_pet_pool_load()

    try:                                       # 客户端字体是 12px 宋体位图字
        f = ImageFont.truetype("C:/Windows/Fonts/simsun.ttc", 12)
    except Exception:                          # noqa: BLE001
        f = None
    places: list[dict] = []
    tags: list[tuple[int, int, str]] = []
    pet_draws: list = []
    pet_boxes: list[tuple[int, int, int, int]] = []
    pet_places: list[dict] = []

    def _pet_box_blocker(box: tuple[int, int, int, int]):
        left, top, right, bottom = box
        for other in pet_boxes:
            ol, ot, o_right, ob = other
            if not (right + 4 <= ol or left >= o_right + 4 or
                    bottom + 4 <= ot or top >= ob + 4):
                return other
        return None

    def _foothold_y(fh: tuple[float, float, float, float], wx: float) -> float:
        fx1, fy1, fx2, fy2 = fh
        return fy1 + (fy2 - fy1) * (wx - fx1) / (fx2 - fx1)

    def _pet_landings(desired_center: float, player_x: float, player_y: float,
                      side: int, min_offset: float) -> list[tuple[float, float, float]]:
        """Closest ground points on the player's level, ahead of the player."""
        out: list[tuple[float, float, float, float]] = []
        for fh in fhs:
            fx1, _fy1, fx2, _fy2 = fh
            lo, hi = (fx1, fx2) if fx1 <= fx2 else (fx2, fx1)
            if hi <= lo:
                continue
            margin = min(6.0, (hi - lo) / 3)
            start, end = lo + margin, hi - margin
            if start > end:
                start = end = (lo + hi) / 2
            if side > 0:
                cand = min(max(desired_center, start), end)
                if cand - player_x < min_offset:
                    continue
            else:
                cand = max(min(desired_center, end), start)
                if player_x - cand < min_offset:
                    continue
            wy = _foothold_y(fh, cand)
            if abs(wy - player_y) > 48:
                continue
            out.append((abs(wy - player_y), abs(cand - desired_center), cand, wy))
        out.sort(key=lambda row: (row[0], row[1]))
        return [(shift, cx, wy) for _dy, shift, cx, wy in out[:12]]
    lo_n, hi_n = player_range if player_range is not None else (0, 5)
    for _ in range(rng.randint(lo_n, hi_n)):
        if pool:
            # 建库产物：seed 决定选哪套 + 哪帧，只读现成 PNG（无 nxchar / 无渲染）
            ent = look_rng.choice(pool)
            if not ent["frames"]:
                continue
            look = {"name": ent["name"]}
            fr = look_rng.choice(ent["frames"])
        else:
            look = _rand_player_look(rng)
            try:
                fr = _player_stand(look["spec"], rng)
            except Exception:                      # noqa: BLE001
                continue
            if fr is None:
                continue
        img = Image.open(fr["path"]).convert("RGBA")
        flip = rng.random() < 0.5
        if flip:                               # 镜像后锚点 = 帧宽 - 原锚点
            img = img.transpose(Image.FLIP_LEFT_RIGHT)
            ox = img.width - fr["ox"]
        else:
            ox = fr["ox"]
        x1, y1, x2, y2 = rng.choice(fhs)
        lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
        if hi <= lo:
            continue
        x = rng.uniform(lo, hi)
        gy = y1 + (y2 - y1) * (x - x1) / (x2 - x1)
        px = round(x - minx - ox)
        py = round(gy - miny - fr["oy"])
        if px < -img.width or py < -img.height \
                or px > im.width + img.width or py > im.height + img.height:
            continue
        im.alpha_composite(img, (px, py))
        # YOLO only: 1-3 random pets per player. Their own rng keeps player
        # placement stable; visible gaps are 0.5-1.5 body widths ahead.
        # Pet anchors snap to a real foothold ahead of the player, so a pet
        # never hangs in the air past the edge of the player's platform. If a
        # landing would cover another pet, the next nearby foothold is tried.
        if pets and pet_pool and pet_rng is not None:
            n_pets = min(len(pet_pool), pet_rng.randint(1, 3))
            chosen_pets: list = []
            units = [0.5, 1.0, 1.5]
            pet_rng.shuffle(units)
            for _try in range(n_pets * 4):
                if len(chosen_pets) >= n_pets:
                    break
                pet = _pet_pick(pet_pool, pet_rng)
                if pet is None or pet in chosen_pets:
                    continue
                chosen_pets.append(pet)
                idx = len(chosen_pets) - 1
                pfr = pet_rng.choice(pet["frames"])
                try:
                    raw_pet = Image.open(pfr["path"]).convert("RGBA")
                except Exception:              # noqa: BLE001 - skip broken frame
                    continue
                preferred = -1 if flip else 1
                gap = max(8, units[idx] * YOLO_PET_BODY_PX
                          + pet_rng.randint(-4, 4))
                min_offset = (img.width + raw_pet.width) / 2 + 8
                for side in (preferred, -preferred):
                    pimg = (raw_pet.transpose(Image.FLIP_LEFT_RIGHT)
                            if side < 0 else raw_pet)
                    pox = (pimg.width - pfr["ox"] if side < 0
                           else pfr["ox"])
                    placed = False
                    for _ in range(8):
                        desired = x + side * (gap + (img.width + pimg.width) // 2)
                        for shift, wx, wy in _pet_landings(
                                desired, x, gy, side, min_offset):
                            if shift > 180:
                                continue
                            ppx = round(wx - minx - pox)
                            ppy = round(wy - miny - pfr["oy"])
                            if not (-pimg.width <= ppx <= im.width + pimg.width
                                    and -pimg.height <= ppy <= im.height + pimg.height):
                                continue
                            box = (ppx, ppy, ppx + pimg.width, ppy + pimg.height)
                            if _pet_box_blocker(box) is not None:
                                continue
                            pet_draws.append((pimg, ppx, ppy))
                            pet_boxes.append(box)
                            pet_places.append({
                                "id": pet.get("id", ""),
                                "name": pet.get("name", ""),
                                "x": ppx, "y": ppy,
                                "w": pimg.width, "h": pimg.height
                            })
                            placed = True
                            break
                        if placed:
                            break
                        gap += 12
                    if placed:
                        break
        # 名字条顶边 = 立绘底边（鞋底）下方 2px —— 真机名字条贴在脚下、不压鞋
        # （2026-11-16 对照真机截图修正：原先 -2 压住鞋底，有交集）
        tags.append((px + img.width // 2, py + img.height + 2, look["name"]))
        places.append({"name": look["name"], "x": px, "y": py,
                       "w": img.width, "h": img.height})
    # Pets go on top of every player, so no later player can cover a companion.
    for pimg, ppx, ppy in pet_draws:
        im.alpha_composite(pimg, (ppx, ppy))
    if not places:
        return (im, [], []) if with_pet_boxes else (im, [])
    if f is not None and tags:
        # 客户端 NAMETAG 背板 = 黑 60% 半透明圆角小条（GraphicsGL.cpp:976）。
        # ImageDraw 直接写像素不混合，背板和文字都画在独立图层上再一次性
        # alpha_composite（背板要能透出下面的地面，文字不能被背板压暗）
        tag_layer = Image.new("RGBA", im.size, (0, 0, 0, 0))
        td = ImageDraw.Draw(tag_layer)
        for tx, ty, nm in tags:
            bb = td.textbbox((tx, ty), nm, font=f, anchor="ma")
            td.rounded_rectangle((bb[0] - 4, bb[1] - 1, bb[2] + 4, bb[3] + 1),
                                 radius=3, fill=(0, 0, 0, 153))
            td.text((tx, ty), nm, font=f, fill=(255, 255, 255, 255),
                    stroke_width=1, stroke_fill=(0, 0, 0, 255), anchor="ma")
        im.alpha_composite(tag_layer)
    if outdir is None:
        return (im, places, pet_places) if with_pet_boxes else (im, places)
    out = outdir / ("preview_players_nobg.png" if no_bg else "preview_players.png")
    (im if no_bg else im.convert("RGB")).save(out)
    return (out, places, pet_places) if with_pet_boxes else (out, places)


# ── 玩家外观池（建库产物，2026-11-18）────────────────────────────────────
# 导出每个窗口原本都要按 seed 现生成一套全新随机外观 → 跑一次 nxchar dump +
# 解码合成几十张图层 PNG。实测单窗口 888ms 里 96.5% 花在这，且 120 窗口 =
# 120 套不同外观、磁盘缓存只命中 7%（.cache/char 堆了 35 万个目录）。
# 改成「加载/转换官方资源时一次性预渲染 N 套」，导出只读现成 PNG：选池用独立
# rng，同 seed 可复现、池大小变化不影响站位、并行与串行一致。注意这是相对旧
# 导出的有意变化（外观来源改了，同 seed 画面不再逐像素相同），旧数据集不受影响。
PLAYER_POOL_DIR = CACHE / "player-pool"
PLAYER_POOL_V = 1                         # 池规则变更时 +1，旧池自动作废
PLAYER_POOL_N = 500                       # 预渲染套数（约 2~3 分钟，一次性）
_PPOOL_LOCK = threading.Lock()
_PPOOL_MEMO: tuple[float, list] | None = None  # (pool.json mtime, items)
_PPOOL_BUILDING = threading.Lock()            # 建池单飞（转换/导出并发触发）


def _ppool_stamp() -> str:
    """池跟 Character.nx 绑定：换数据源/重转人物素材后自动作废。"""
    try:
        p = _char_nx()
        st = p.stat()
        return f"{st.st_mtime_ns}:{st.st_size}:{CHAR_DUMP_V}:{PLAYER_POOL_V}:{PLAYER_POOL_N}"
    except Exception:                          # noqa: BLE001
        return ""


def _ppool_write_manifest(d: dict) -> None:
    """原子替换写 pool.json（带重试）。

    WebUI 每 15s 轮询 /api/state → 读 pool.json；Windows 上读句柄没开
    FILE_SHARE_DELETE，正好撞上 os.replace 会抛 WinError 5。建池 500 套
    每套都落一次 manifest，撞一次就整轮白跑（实测第 107 套撞过），必须重试。
    """
    tmp = PLAYER_POOL_DIR / "pool.tmp.json"
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    err = None
    for i in range(10):
        try:
            os.replace(tmp, PLAYER_POOL_DIR / "pool.json")
            return
        except OSError as e:               # noqa: PERF203 - 等读句柄释放
            err = e
            time.sleep(0.05 * (i + 1))
    raise err


def _ppool_manifest() -> dict | None:
    try:
        d = json.loads((PLAYER_POOL_DIR / "pool.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if d.get("v") != PLAYER_POOL_V or d.get("stamp") != _ppool_stamp():
        return None
    items = d.get("items")
    if not isinstance(items, list) or not items:
        return None
    # 池文件被手删 / 拷走一半时不能算就绪：整套逐帧验，缺一张就重建
    for it in items:
        frs = it.get("frames") or []
        if not frs or not all((PLAYER_POOL_DIR / fr["file"]).is_file()
                             for fr in frs):
            return None
    # 自动槽位 0..N-1 必须齐全：只手动加了一套（idx >= N）不算建好，
    # 否则「⬇ 转换缺失数据」会跳过补建，导出就只剩这一套外观
    have = {it.get("idx") for it in items if isinstance(it.get("idx"), int)}
    if not all(i in have for i in range(PLAYER_POOL_N)):
        return None
    return d


def _ppool_available() -> bool:
    """有没有可建池的人物数据源（Character.nx 存在）。classic 模式指工作区。"""
    try:
        return _char_nx().is_file()
    except Exception:                          # noqa: BLE001
        return False


def _player_pool_ready() -> bool:
    return _ppool_manifest() is not None


def _player_pool_state() -> dict:
    d = _ppool_manifest()
    return {"dir": str(PLAYER_POOL_DIR), "ready": d is not None,
            "count": len(d["items"]) if d else 0,
            "building": _PPOOL_BUILDING.locked(), "target": PLAYER_POOL_N,
            "available": _ppool_available()}


def _player_pool_load() -> list:
    """导出侧读池：[{name, frames:[{path,w,h,ox,oy}]}, ...]；没建好返回 []。

    每个窗口都会调一次 → 按 pool.json 的 mtime 缓存（stat 一次即可），
    池重建后 mtime 变了自动重读；manifest 里的戳再负责数据源过期。
    """
    global _PPOOL_MEMO
    mf = PLAYER_POOL_DIR / "pool.json"
    try:
        mt = mf.stat().st_mtime_ns
    except OSError:
        return []
    with _PPOOL_LOCK:
        if _PPOOL_MEMO is not None and _PPOOL_MEMO[0] == mt:
            return _PPOOL_MEMO[1]
    d = _ppool_manifest()
    if d is None:
        return []                              # 数据源换了 / 版本旧了
    items = []
    for it in d["items"]:
        frs = []
        for fr in it.get("frames") or []:
            p = PLAYER_POOL_DIR / fr["file"]
            if not p.is_file():                # 池文件被删 → 整套跳过，不输出半套
                break
            frs.append({"path": p, "w": fr["w"], "h": fr["h"],
                        "ox": fr["ox"], "oy": fr["oy"]})
        if frs:
            items.append({"name": it["name"], "frames": frs,
                          "manual": bool(it.get("spec"))})
    with _PPOOL_LOCK:
        _PPOOL_MEMO = (mt, items)
    return items


PET_YOLO_DIR = EXPORTS / "pets"
YOLO_PET_BODY_PX = 52
_PET_YOLO_LOCK = threading.Lock()
_PET_YOLO_MEMO: tuple[tuple[int, int], list] | None = None
_PET_YOLO_ANIMS = ("stand1", "stand0", "stand2", "stand")
# Pet.nx has no rarity field. ID order acts as an explicit sampling preference:
# every 10 usable pets share one weight, with that weight halving every 256
# usable pets; unused or one-frame pets stay downweighted regardless of ID.
_PET_WEIGHT_GROUP_SIZE = 10
_PET_WEIGHT_HALF_LIFE = 256
_PET_WEIGHT_MIN = 0.02
_PET_WEIGHT_UNDERWEIGHTED = 0.01
_PET_USAGE_NAME_RE = re.compile(r"^[（(][^）)]*(?:未用|废弃)[^）)]*[）)]", re.I)


def _yolo_pet_pool_load() -> list:
    """YOLO pet frames from .exports/pets/manifest.csv, cached by manifest stamp.

    One standing animation per pet is enough for random companions; keeping only
    a few frames avoids rescanning 100k manifest rows for every map window.
    """
    global _PET_YOLO_MEMO
    man = PET_YOLO_DIR / "manifest.csv"
    try:
        st = man.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return []
    with _PET_YOLO_LOCK:
        if _PET_YOLO_MEMO is not None and _PET_YOLO_MEMO[0] == key:
            return _PET_YOLO_MEMO[1]
    try:
        man_text = man.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        try:
            man_text = man.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return []
    try:
        dirs = [d for d in PET_YOLO_DIR.iterdir() if d.is_dir()]
    except OSError:
        return []
    by_id: dict[str, Path] = {}
    for d in dirs:
        by_id.setdefault(d.name.split("_", 1)[0], d)
    candidate_dirs: dict[str, Path] = {}
    best: dict[str, tuple[int, list]] = {}
    names: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(man_text)):
        pid = str(row.get("id") or "").strip()
        if not pid.isdigit():
            continue
        names.setdefault(pid, str(row.get("name") or "").strip())
        anim = str(row.get("anim") or "").strip()
        if anim not in _PET_YOLO_ANIMS:
            continue
        if not str(row.get("frame") or "").strip().isdigit():
            continue
        prio = _PET_YOLO_ANIMS.index(anim)
        cur = best.get(pid)
        if cur is not None and cur[0] <= prio:
            # Prefer frame 0. Consecutive rows within the same animation then
            # preserve natural motion instead of mixing several standing modes.
            if cur[0] < prio or len(cur[1]) >= 12 or "path" not in cur[1][-1]:
                continue
        base = by_id.get(pid)
        if base is None:
            base = candidate_dirs.get(pid)
            if base is None:
                base = next((d for d in dirs
                             if d.name.split("_", 1)[0] == pid), None)
                if base is not None:
                    candidate_dirs[pid] = base
            if base is None:
                continue
        fn = str(row.get("file") or "").strip()
        if not fn:
            continue
        path = base / Path(fn).name
        if not path.is_file():
            continue
        try:
            w, h, ox, oy = (int(row[k]) for k in ("w", "h", "ox", "oy"))
        except (KeyError, TypeError, ValueError):
            continue
        fr = {"path": path, "w": w, "h": h, "ox": ox, "oy": oy}
        if cur is None or cur[0] > prio:
            best[pid] = (prio, [fr])
        else:
            cur[1].append(fr)
    pets = [{"id": pid, "name": names.get(pid, ""), "frames": frs}
            for pid, (_prio, frs) in sorted(best.items(), key=lambda row: int(row[0]))
            if frs]
    _pet_weights_assign(pets)
    ramped = sum(p["weight"] > _PET_WEIGHT_MIN for p in pets)
    hidden = sum(p["weight"] == _PET_WEIGHT_UNDERWEIGHTED for p in pets)
    with _PET_YOLO_LOCK:
        _PET_YOLO_MEMO = (key, pets)
    _yolo_log("pets: priority=ID order in 10-pet buckets (not Pet.nx rarity); "
              f"pool={len(pets)} ramped={ramped} downweighted={hidden}")
    return pets


def _pet_weights_assign(pets: list) -> None:
    """Prioritize ascending numeric IDs in 10-pet weight groups."""
    usable = [p for p in pets
              if p["name"] and len(p["frames"]) > 1
              and not _PET_USAGE_NAME_RE.search(p["name"])]
    ids = sorted({int(p["id"]) for p in usable})
    ranked = {pid: rank for rank, pid in enumerate(ids, start=1)}
    for pet in pets:
        pid = int(pet["id"])
        rank = ranked.get(pid)
        if rank is None:
            pet["weight"] = _PET_WEIGHT_UNDERWEIGHTED
            continue
        group = (rank - 1) // _PET_WEIGHT_GROUP_SIZE
        group_start = group * _PET_WEIGHT_GROUP_SIZE + 1
        pet["id_rank"] = rank
        pet["weight_group"] = group + 1
        pet["weight"] = max(_PET_WEIGHT_MIN,
                            0.5 ** ((group_start - 1) /
                                    _PET_WEIGHT_HALF_LIFE))


def _pet_pick(pool: list, rng: random.Random) -> dict | None:
    if not pool:
        return None
    # Random start offset keeps pet choices from tracking pool order directly.
    offset = rng.getrandbits(32) % len(pool)
    total = sum(float(p.get("weight") or 0) for p in pool)
    if total <= 0:
        return pool[offset]
    point = rng.random() * total
    for delta in range(len(pool)):
        p = pool[(offset + delta) % len(pool)]
        point -= float(p.get("weight") or 0)
        if point <= 0:
            return p
    return pool[-1]

def _player_pool_build(log=None, prog=None, force: bool = False) -> dict:
    """预渲染 N 套随机玩家外观（断点续跑，每套完成就更新 manifest）。

    跟「⬇ 转换缺失数据」同一条后台链：Character.nx 转完自动接着建。
    池是自包含的（PNG 复制进 player-pool/），不依赖 .cache/char 那 35 万目录。
    """
    global _PPOOL_MEMO
    def say(s: str) -> None:
        if log:
            log(s)
    if _player_pool_ready() and not force:
        return {"started": False, "message": "玩家外观池已就绪"}
    if not _PPOOL_BUILDING.acquire(blocking=False):
        return {"started": False, "message": "玩家外观池正在构建"}
    try:
        stamp = _ppool_stamp()
        if not stamp:
            raise CliError("没有 Character.nx —— 先转换官方资源", 1)
        PLAYER_POOL_DIR.mkdir(parents=True, exist_ok=True)
        # 续跑：按槽位 idx 复用已完成且文件还在的条目（force 则全部重建），
        # 不能按 len(items) 往后接——中间缺一套会让后面的编号撞车覆盖旧 PNG
        by_idx: dict[int, dict] = {}
        if not force:
            try:
                old = json.loads((PLAYER_POOL_DIR / "pool.json").read_text(
                    encoding="utf-8"))
                if old.get("stamp") == stamp:
                    for it in (old.get("items") or []):
                        if not isinstance(it.get("idx"), int):
                            continue
                        frs = it.get("frames") or []
                        if frs and all((PLAYER_POOL_DIR / fr["file"]).is_file()
                                       for fr in frs):
                            by_idx[it["idx"]] = it
            except (OSError, ValueError, TypeError):
                pass
        rng = random.Random(20261118)         # 固定 seed：池内容可复现
        say(f"构建玩家外观池（{PLAYER_POOL_N} 套，已有 {len(by_idx)} 套）…")
        for i in range(PLAYER_POOL_N):
            if i in by_idx:
                look = _rand_player_look(rng)  # 消耗同样随机序列，保证后续套稳定
                continue
            look = _rand_player_look(rng)
            try:
                res = c_char_render({**look["spec"], "actions": ["stand1"]})
            except Exception as e:             # noqa: BLE001
                say(f"  第 {i} 套渲染失败（{e}），跳过")
                # 失败也让 rng 继续往前走，保证后续套内容稳定
                continue
            frs = []
            for k, fr in enumerate(f for f in res.get("frames", [])
                                   if f.get("action") == "stand1"):
                src = Path(res["dir"]) / f"f_{fr['action']}_{fr['frame']}.png"
                if not src.is_file():
                    continue
                fn = f"p{i:03d}_{k}.png"
                (PLAYER_POOL_DIR / fn).write_bytes(src.read_bytes())
                frs.append({"file": fn, "w": fr["w"], "h": fr["h"],
                            "ox": fr["ox"], "oy": fr["oy"]})
            if not frs:
                say(f"  第 {i} 套没有 stand1 帧，跳过")
                continue
            by_idx[i] = {"idx": i, "name": look["name"], "frames": frs}
            items = [by_idx[k] for k in sorted(by_idx)]
            # 每套落一次 manifest：中途停/崩溃下次从已有条目续跑
            _ppool_write_manifest({"v": PLAYER_POOL_V, "stamp": stamp,
                                   "items": items})
            if prog:
                prog(len(items), PLAYER_POOL_N)
        items = [by_idx[k] for k in sorted(by_idx)]
        with _PPOOL_LOCK:                      # 重建后让导出侧的 memo 失效
            _PPOOL_MEMO = None
        say(f"玩家外观池就绪 ✔（{len(items)} 套 → {PLAYER_POOL_DIR}）")
        return {"started": True, "count": len(items)}
    finally:
        _PPOOL_BUILDING.release()
        with _PPOOL_LOCK:
            _PPOOL_MEMO = None


def _ppool_items_loose() -> list:
    """宽松读池（列表展示用）：只验版本/戳/文件在，不要求自动槽位 0..N-1 齐全。

    用户手动加了一套、自动池还没补建时，也要能在界面上看到那一套；导出侧
    仍走严格的 `_player_pool_load()`，半套池不参与合成。
    """
    try:
        d = json.loads((PLAYER_POOL_DIR / "pool.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if d.get("v") != PLAYER_POOL_V or d.get("stamp") != _ppool_stamp():
        return []
    items = []
    for it in d.get("items") or []:
        frs = []
        for fr in it.get("frames") or []:
            p = PLAYER_POOL_DIR / fr["file"]
            if not p.is_file():
                break
            frs.append({"path": p, "w": fr["w"], "h": fr["h"],
                        "ox": fr["ox"], "oy": fr["oy"]})
        if frs:
            items.append({"name": it["name"], "frames": frs,
                          "manual": bool(it.get("spec"))})
    return items


def c_ppool_list() -> dict:
    """人物素材页右侧「外观池」栏：每套用第一帧当缩略图（走 /preview/ 静态路由）。"""
    out = []
    for it in _ppool_items_loose():
        fr = it["frames"][0]
        out.append({"name": it["name"], "n": len(it["frames"]),
                    "url": "/preview/" + fr["path"].relative_to(CACHE).as_posix(),
                    "w": fr["w"], "h": fr["h"], "manual": it.get("manual", False)})
    return {"ready": _player_pool_ready(), "items": out,
            "state": _player_pool_state()}


def c_ppool_add(body: dict) -> dict:
    """把人物素材页当前选装追加进外观池（手动条目，idx 排在自动 N 套之后）。

    渲染走 c_char_render（per-key 缓存，重复加几乎不耗时），stand1 帧复制进
    player-pool/；归一化 spec 去重避免同一套刷屏。池没建满时只追加、不触发
    2 分钟的全量建池——数据源面板会显示「未建」，点「⬇ 转换缺失数据」补齐
    自动槽位时 by_idx 续跑会保留这些手动条目。
    """
    spec_in = body.get("spec") if isinstance(body, dict) else None
    if not isinstance(spec_in, dict) or not spec_in:
        raise CliError("spec 必填（人物素材页当前的选装）", 1)
    if not _ppool_available():
        raise CliError("没有 Character.nx —— 先转换官方人物素材", 1)
    res = c_char_render({**spec_in, "actions": ["stand1"]})
    src = [(Path(res["dir"]) / f"f_{fr['action']}_{fr['frame']}.png", fr)
           for fr in res.get("frames", []) if fr.get("action") == "stand1"]
    src = [(p, fr) for p, fr in src if p.is_file()]
    if not src:
        raise CliError("这套选装没有 stand1 帧，加不进池", 1)
    sp = res["spec"]                       # 归一化后的 spec，用于去重
    if not _PPOOL_BUILDING.acquire(blocking=False):
        raise CliError("玩家外观池正在构建，稍后再加", 1)
    try:
        stamp = _ppool_stamp()
        if not stamp:
            raise CliError("没有 Character.nx —— 先转换官方人物素材", 1)
        PLAYER_POOL_DIR.mkdir(parents=True, exist_ok=True)
        mf = PLAYER_POOL_DIR / "pool.json"
        try:
            d = json.loads(mf.read_text(encoding="utf-8"))
            items = d.get("items") if d.get("v") == PLAYER_POOL_V \
                and d.get("stamp") == stamp else []
        except (OSError, ValueError, AttributeError, TypeError):
            items = []
        if not isinstance(items, list):
            items = []
        for it in items:
            if it.get("spec") == sp:
                return {"added": False, "count": len(items),
                        "message": f"这套选装已在池里（{it.get('name') or '无名'}）"}
        idx = max([PLAYER_POOL_N - 1] +
                  [it["idx"] for it in items if isinstance(it.get("idx"), int)]) + 1
        frs = []
        for k, (p, fr) in enumerate(src):
            fn = f"p{idx:03d}_{k}.png"
            (PLAYER_POOL_DIR / fn).write_bytes(p.read_bytes())
            frs.append({"file": fn, "w": fr["w"], "h": fr["h"],
                        "ox": fr["ox"], "oy": fr["oy"]})
        name = (body.get("name") or "").strip() \
            or (random.choice(PLAYER_NAME_PRE) + random.choice(PLAYER_NAME_SUF))
        items.append({"idx": idx, "name": name, "spec": sp, "frames": frs})
        _ppool_write_manifest({"v": PLAYER_POOL_V, "stamp": stamp,
                               "items": items})
        with _PPOOL_LOCK:
            _PPOOL_MEMO = None
        hint = "" if _player_pool_ready() else \
            "（自动槽位还没补齐：数据源面板点「⬇ 转换缺失数据」建满后才参与导出）"
        return {"added": True, "idx": idx, "name": name,
                "count": len(items), "hint": hint}
    finally:
        _PPOOL_BUILDING.release()


def _map_cache_fresh(outdir: Path) -> bool:
    """导出缓存是否还能用：map.json 可解析且带 miniMap（旧版 nxmap 不导小地图），
    且数据源戳一致（换了数据源——比如从 v0.83 换国服——旧缓存全部视为过期）。
    现代服背景还需要 canvas origin（ox/oy）和客户端绘制序号（slot），
    旧转换结果没有这些字段，一律重转。"""
    try:
        mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
        if "miniMap" not in mj:
            return False
        if mj.get("cacheV") != 2:
            return False
        for slot, b in enumerate(mj.get("back", [])):
            if "ox" not in b or "oy" not in b or b.get("slot") != slot:
                return False
        stamp = outdir / ".srcstamp"
        return stamp.read_text().strip() == str((_nx_dir() / "Map.nx").stat().st_mtime)
    except Exception:
        return False


def _map_cache_stamp(outdir: Path) -> None:
    try:
        (outdir / ".srcstamp").write_text(
            str((_nx_dir() / "Map.nx").stat().st_mtime), encoding="utf-8")
    except OSError:
        pass


def _res_url(p: Path) -> str:
    """缓存/导出目录里的文件 → 静态路由 URL。怀旧服大图库在 .cache\\wzjs-map
    下（窗口导出也写在那），统一按 /preview/ 走，和 preview 模式一致。"""
    try:
        return "/preview/" + p.relative_to(CACHE).as_posix()
    except ValueError:
        return "/exports/" + p.relative_to(EXPORTS).as_posix()


def c_map_export(mid: str, preview: bool = False, mobs: bool = False,
                 density: int = 1, view: tuple | None = None,
                 seed: str | None = None,
                 _visited: set | None = None,
                 no_bg: bool = False,
                 cls: bool = False,
                 drops: bool = False,
                 players: bool = False) -> dict:
    """导出一张地图：map.json（life/foothold/ladderRope）+ 全部贴图 + 渲染预览图。

    cls=True 走怀旧服 WZJS 大图库（.cache\\wzjs-map\\<id>\\，导入时已建好），
    map_dir 与 nxmap 同构，下游渲染全部复用；id 是不带前导零的页名。

    链接图（info/link，自己的 img 是空的）自动顺链导出目标图，返回带 link 字段。
    mobs=True 时预览图把怪随机画到地面上（preview_mobs.png，沿 rx 巡逻区间散布、
    foothold 落地，大 BOSS 不合成）；seed 缺省每次随机，传同值可复现同一布局。
    drops=True 再撒一层掉落物（preview_drops.png）：只掉本图怪的掉落表里的
    东西、掉落点跟刷怪点走（金币 4 档 + chance 加权道具）。
    view=(x, y) 是导出窗口（VIEW_W×VIEW_H = 客户端画面 1366×768）的左上角世界坐标；
    缺省取地图正中。导出文件统一是 1366×768，窗口超出地图边界的地方补空白。
    life_points 是刷怪点（x, y 已按客户端规则落到 cy 地面），overlay 是
    世界坐标→预览图的变换（minx/miny/s/w/h），两者配合可在任何客户端复现点位。
    foothold_segs 是全部地面段（前端随机摆怪用它做贴地插值）。
    """
    ws = _need_ws()
    mid = str(mid).strip()
    if cls:
        return _cls_map_export(mid, preview, mobs, density, view, seed,
                               _visited if _visited is not None else set(),
                               no_bg, drops, players)
    if not re.fullmatch(r"\d{9}", mid):
        raise CliError("地图 id 应该是 9 位数字", 2)
    visited = _visited if _visited is not None else set()
    if mid in visited:
        raise CliError(f"link 成环了：{' → '.join(sorted(visited))} → {mid}", 1)
    visited.add(mid)
    root = CACHE if preview else EXPORTS
    outdir = (root / "map" / mid) if preview else (EXPORTS / "maps" / mid)

    if not _map_cache_fresh(outdir):
        outdir.parent.mkdir(parents=True, exist_ok=True)
        # 覆盖式刷新，不整目录重删：nxmap 会重写 map.json 与引用到的贴图，
        # 旧版本缓存的遗留 PNG 留着无害（渲染只按 map.json 引用取图），
        # 而且几百个文件的整目录删除在部分环境会被批量删除保护拦下
        _run(["nxmap", mid, str(outdir)], _nx_dir(), timeout=600)
    if not (outdir / "map.json").exists():
        raise CliError(f"nxmap 没产出 map.json（这个 id 存在吗？{mid}）", 1)
    _map_cache_stamp(outdir)
    mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))

    # 链接图：拿目标图的数据渲染（客户端同款行为）
    link = str(mj.get("info", {}).get("link") or "").strip()
    if link and link != mid and re.fullmatch(r"\d{9}", link):
        d = c_map_export(link, preview, mobs, density, view, seed,
                         visited, no_bg=no_bg, drops=drops, players=players)
        d["link"] = {"from": mid, "to": link}
        return d

    return _map_export_inner(ws, mid, preview, mobs, density, view, visited,
                             seed=seed, outdir=outdir, mj=mj, no_bg=no_bg,
                             drops=drops, modern_bg=True)


def _cls_map_export(mid: str, preview: bool, mobs: bool, density: int,
                    view: tuple | None, seed: str | None,
                    visited: set, no_bg: bool, drops: bool = False,
                    players: bool = False) -> dict:
    """怀旧服 WZJS 大图导出：map_dir 已在导入时建好（.cache\\wzjs-map\\<id>），
    这里只负责读 map.json + 复用渲染管线。id 是不带前导零的页名（如 101040000
    也可能像 20000 这样短），链接图语义与国服相同（顺链渲染目标图）。"""
    ws = _need_ws()
    if not re.fullmatch(r"\d{1,9}", mid):
        raise CliError("地图 id 应该是数字（WZJS 页名）", 2)
    if mid in visited:
        raise CliError(f"link 成环了：{' → '.join(sorted(visited))} → {mid}", 1)
    visited.add(mid)
    if not _wzjs_ready():
        raise CliError("怀旧服大图库还没建好 —— 数据源面板点「⬇ 转换缺失数据」", 1)
    outdir = WZJS_MAP / mid
    if not (outdir / "map.json").exists():
        raise CliError(f"怀旧服大图库里没有 {mid}（可能个别图转换失败，"
                       f"明细见 {WZJS_BUILT}）", 1)
    mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
    link = str(mj.get("info", {}).get("link") or "").strip()
    if link and link != mid and re.fullmatch(r"\d{1,9}", link):
        d = _cls_map_export(link, preview, mobs, density, view, seed,
                            visited, no_bg, drops, players)
        d["link"] = {"from": mid, "to": link}
        return d
    return _map_export_inner(ws, mid, preview, mobs, density, view, visited,
                             seed=seed, outdir=outdir, mj=mj, no_bg=no_bg,
                             drops=drops, players=players, cls=True)


# ── 全库出图（map-all）──────────────────────────────────────────────────────
# 临时脚本 scripts/_maptest.py 的正式版：把每张图的预览缓存
# （map.json + 贴图 + preview.png，WebUI「预览」同一条链路）批量建好，
# 顺带把全库「能否正常显示」验了一遍。断点续跑，中断重跑自动跳过。
MAPALL_BASE = ROOT / ".build" / "mapall"


def _map_all_one(mid: str) -> dict:
    """子进程里给一张图建预览缓存（与 WebUI「预览」完全同链路）。"""
    t0 = time.time()
    outdir = CACHE / "map" / mid
    try:
        # 已有新鲜缓存 + 预览图：跳过（用户浏览过的图秒过）
        if (_map_cache_fresh(outdir) and (outdir / "preview.png").exists()
                and (outdir / "preview.png").with_suffix(".meta").exists()):
            return {"id": mid, "ok": True, "skip": True, "sec": 0.0}
        outdir.mkdir(parents=True, exist_ok=True)
        _run(["nxmap", mid, str(outdir)], _nx_dir(), timeout=600)
        mjf = outdir / "map.json"
        if not mjf.exists():
            return {"id": mid, "ok": False, "err": "nxmap 没产出 map.json",
                    "sec": round(time.time() - t0, 1)}
        # 链接图跟随（客户端同款）：目标图的贴图要导进同一目录
        seen = {mid}
        mj = json.loads(mjf.read_text(encoding="utf-8"))
        for _ in range(3):
            link = str(mj.get("info", {}).get("link") or "").strip()
            if not (link.isdigit() and link not in seen):
                break
            seen.add(link)
            _run(["nxmap", link, str(outdir)], _nx_dir(), timeout=600)
            mj = json.loads(mjf.read_text(encoding="utf-8"))
        _map_cache_stamp(outdir)
        size = _render_preview(outdir, outdir / "preview.png")
        if (size.get("w") or 0) <= 0 or (size.get("h") or 0) <= 0:
            return {"id": mid, "ok": False,
                    "err": f"渲染尺寸异常 {size.get('w')}x{size.get('h')}",
                    "sec": round(time.time() - t0, 1)}
        return {"id": mid, "ok": True, "w": size["w"], "h": size["h"],
                "sec": round(time.time() - t0, 1)}
    except Exception as e:                     # noqa: BLE001
        return {"id": mid, "ok": False,
                "err": f"{type(e).__name__}: {str(e)[:300]}",
                "sec": round(time.time() - t0, 1)}


def _map_all_done_ids() -> set:
    """断点续跑的已完成集合：results.jsonl 里 ok 的 id + 已有可用缓存的图。"""
    done: set = set()
    res = MAPALL_BASE / "results.jsonl"
    if res.exists():
        for ln in res.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(ln.strip())
                if r.get("ok"):
                    done.add(r["id"])
            except Exception:                  # noqa: BLE001
                pass
    return done


def _map_all_pending() -> list:
    """还差哪些图没出（决定转换任务要不要并上全库出图这一步）。"""
    mapnx = _nx_dir() / "Map.nx"
    if not mapnx.exists():
        return []
    ids = [i for i in c_maps()["maps"] if re.fullmatch(r"\d{9}", i)]
    done = _map_all_done_ids()
    return [i for i in ids
            if i not in done and not (CACHE / "map" / i / "preview.png").exists()]


def c_map_all(workers: int = 2, log=None, prog=None) -> dict:
    """全库出图：把所有地图的预览缓存批量建好（WebUI 预览同一条链路）。

    跑完之后浏览任何图都是秒开（不用现场 nxmap + 渲染大图），同时等于把
    全库「能否正常显示」全验了一遍。断点续跑：已完成记录在
    .build/mapall/results.jsonl，中断/停掉后重跑自动跳过。
    workers 默认 2 —— 抢得少，跑的时候照样能浏览地图（8 个 worker 会把
    23G Map.nx 和 CPU 全占了，网页点新图会卡几分钟）。
    """
    from concurrent.futures import ProcessPoolExecutor, as_completed
    _need_ws()
    workers = max(1, min(16, int(workers)))
    ids = [i for i in c_maps()["maps"] if re.fullmatch(r"\d{9}", i)]
    MAPALL_BASE.mkdir(parents=True, exist_ok=True)
    res_path = MAPALL_BASE / "results.jsonl"
    done_ids = _map_all_done_ids()
    todo = [i for i in ids if i not in done_ids]
    total = len(ids)
    say = log or print
    say(f"全库出图: 库里 {total} 张，已出 {len(done_ids)}，本轮 {len(todo)}（workers={workers}）")
    stats = {"total": total, "done": len(done_ids), "ok": len(done_ids),
             "fail": 0, "sec": 0.0}
    if not todo:
        return {**stats, "started": False}
    t0 = time.time()
    n = 0
    with res_path.open("a", encoding="utf-8") as rf, \
            ProcessPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_map_all_one, i) for i in todo]
        for fu in as_completed(futs):
            r = fu.result()
            rf.write(json.dumps(r, ensure_ascii=False) + "\n")
            rf.flush()
            n += 1
            stats["done"] += 1
            stats["sec"] += r.get("sec") or 0
            if r.get("ok"):
                stats["ok"] += 1
            else:
                stats["fail"] += 1
                say(f"✗ {r['id']}: {r['err']}")
            if n % 50 == 0 or n == len(todo):
                el = time.time() - t0
                left = len(todo) - n
                eta = el / max(1, n) * left / 60
                frac = stats["done"] / max(1, total)
                stage = f"全量出图 {stats['done']}/{total}"
                if prog:
                    prog(stage, frac)
                say(f"… {stage}（预计还要 {eta:.0f} 分钟）")
    say(f"全库出图完成: {stats['ok']}/{total} 可显示，失败 {stats['fail']}")
    return {**stats, "started": True,
            "elapsed_min": round((time.time() - t0) / 60, 1)}


def _minimap_xy(mm: dict, x, y) -> tuple[float, float]:
    """世界坐标 → 小地图 PNG 像素；预览 HUD、窗口导出、寻路数据共用唯一映射。"""
    scale = float(mm.get("scale") or 1.0) or 1.0
    cx = float(mm.get("center_x") or 0)
    cy = float(mm.get("center_y") or 0)
    sx = float(mm.get("sx") or 1.0)
    sy = float(mm.get("sy") or 1.0)
    bx = float(mm.get("bbox_x") or 0)
    by = float(mm.get("bbox_y") or 0)
    return (round((float(x) + cx) / scale * sx - bx, 1),
            round((float(y) + cy) / scale * sy - by, 1))


def _minimap_payload(outdir: Path, root: Path, mj: dict, meta: dict) -> dict | None:
    """把 nxmap 导出的 miniMap 数据整理成前端可直接渲染的小地图。

    客户端 UIMiniMap 的坐标规则（UIMiniMap.cpp）：
        scale = 2^mag；画布像素 = (世界坐标 + centerX/centerY) / scale
    传送门只画 pt=2 的（update_static_markers 同款）；怪/NPC 用 cy 落地，
    与 life_points 一致。坐标换算在这里做完，前端只按像素摆点。
    """
    mm = mj.get("miniMap")
    if not (mm and mm.get("img")):
        return None
    nx_cw, nx_ch = int(mm.get("cw") or 0), int(mm.get("ch") or 0)
    # 怀旧服 Unity 客户端显示的是 bundle 里的 canvas（Mask 视口 + 可平移 Canvas）。
    # 只有 WZJS 怀旧服管线能取这张图，现代服绝不能因同名 id 串到怀旧服素材。
    bundle = CLS_MMIDX / f"{outdir.name}.png"
    try:
        outdir.relative_to(WZJS_MAP)
        use_bundle = bundle.is_file()
    except ValueError:
        use_bundle = False
    canvas = outdir / "img" / str(mm["img"])
    auto = False
    if (mm.get("cw") or 0) <= 1:
        # 退化 canvas：有自动生成的兜底图就用它（找图索引/HUD/导出三处共用）
        fb = MMIDX / f"{outdir.name}.png"
        try:
            from PIL import Image as _Img
            if fb.exists() and _Img.open(fb).size > (1, 1):
                canvas = fb
                auto = True
        except Exception:                      # noqa: BLE001
            pass
    if use_bundle:
        canvas = bundle                        # 实验版：bundle canvas 覆盖 NX 图
        auto = False
    if not canvas.exists():
        return None
    try:
        scale = 2.0 ** float(mm.get("mag", 0))
    except (TypeError, ValueError, OverflowError):
        scale = 1.0
    cx, cy = float(mm.get("centerX", 0)), float(mm.get("centerY", 0))

    # 现代 NX canvas 直接以 (0,0) 对齐；怀旧服 bundle canvas 是完整 canvas 按
    # alpha bbox 做的 1:1 裁剪图，所以这里只换算裁剪起点，不能按整图尺寸再缩放。
    bx, by = 0, 0
    if use_bundle:
        try:
            from PIL import Image as _Img
            cw, ch = _Img.open(canvas).size
        except Exception:                       # noqa: BLE001
            cw, ch = nx_cw, nx_ch
        # 客户端 UIMiniMap.prefab：Mask(RectMask2D) 是固定视口，Canvas(pivot 0,1)
        # 是运行时可平移的内容层，LayerObject(地形)/LayerMyUser(玩家点) 都挂里面。
        # REA IL2CPP 元数据明文方法 SetScrollTarget/UpdateScroll/GetYPosInScroll +
        # 字段 m_ContentTransform/m_MaskTransform/m_ScrollTarget/scrollRect/viewport，
        # 证实是「镜头跟着人物滚动」，不是把整张 canvas 底部对齐钉死。
        # 视口高度 = canvas 高度。客户端是整张 canvas 原尺寸显示，不是把
        # canvas 固定裁进 108px 视口；超高 canvas 才需要滚动。
        view_h = ch
        scroll_max = 0
        crop_y = 0
        sx = sy = 1.0
        # 完整 canvas 的 alpha bbox 与 bundle PNG 尺寸一致；万一客户端以后改了
        # 导出尺寸，仍按 bbox → PNG 的真实比例换算，而不是拿 nx_cw/nx_ch 压缩。
        try:
            full = next((outdir / "img").glob(f"*_{outdir.name}_miniMap_canvas.png"), None)
            if full:
                from PIL import Image as _FullImg
                bbox = _FullImg.open(full).convert("RGBA").getbbox()
                if bbox:
                    bx, by, right, bottom = bbox
                    bw, bh = right - bx, bottom - by
                    if bw > 0 and bh > 0:
                        sx = cw / bw
                        sy = ch / bh
        except Exception:                       # noqa: BLE001
            bx, by, sx, sy = 0, 0, 1.0, 1.0
    else:
        view_h, crop_y, scroll_max, sx, sy = 0, 0, 0, 1.0, 1.0

    mapping = {"center_x": cx, "center_y": cy, "scale": scale,
               "sx": sx, "sy": sy, "bbox_x": bx, "bbox_y": by}

    def px(x, y) -> dict:
        # 完整 canvas 坐标（不扣镜头）。地形/所有标记/玩家点都挂在同一个内容层里，
        # 一起随视口平移 —— 静态导出才在 _minimap_composite 里按 crop_y 裁一次。
        qx, qy = _minimap_xy(mapping, x, y)
        return {"x": qx, "y": qy}

    prefix = "/preview/" if root is CACHE else "/exports/"
    if use_bundle:
        url = f"/preview/minimap-cls/{outdir.name}.png"
    elif auto:
        url = f"/preview/minimap/{outdir.name}.png"   # 兜底图在 CACHE/minimap/，不在 root 下
        try:
            from PIL import Image as _Img
            cw, ch = _Img.open(canvas).size           # 兜底图的真实尺寸（≠ WZ 里的 1×1）
        except Exception:                             # noqa: BLE001
            cw, ch = mm.get("cw") or 0, mm.get("ch") or 0
    else:
        url = prefix + canvas.relative_to(root).as_posix()
        cw, ch = mm.get("cw") or 0, mm.get("ch") or 0
    portals = [{"pn": p.get("pn", ""),
                **px(p.get("x", 0), p.get("y", 0)),
                "tm": p.get("tm", 0), "tmn": p.get("tmn", "")}
               for p in mj.get("portal", []) if p.get("pt") == 2]
    npcs, mobs = [], []
    if not auto:                                      # 自动生成的图只留传送点
        for l in mj.get("life", []):
            t = l.get("type")
            if t not in ("m", "n"):
                continue
            y = l.get("cy") if l.get("fh") and l.get("cy") is not None else l.get("y", 0)
            k = str(l.get("id", "")).lstrip("0")
            q = px(l.get("x", 0), y)
            if t == "m":
                mobs.append({**q, "id": k,
                             "name": meta.get(k, {}).get("name") or mob_names().get(k) or "",
                             "tier": meta.get(k, {}).get("tier", "normal")})
            else:
                npcs.append({**q, "id": k})
    return {"url": url,
            "img_file": str(canvas),
            "src": "bundle" if use_bundle else ("auto" if auto else "nx"),
            # 经典版精灵是“顶边落地面”的锚点；bundle 小地图按 minimap_px 绘制
            # 会让标记整体下沉一个身位，这里单独把标记顶边上提 7px。
            "marker_top_offset_px": -7 if use_bundle else 0,
            "view_h": view_h or ch, "crop_y": crop_y,
            # 镜头可平移范围：人物跟随时 clamp(py - view_h/2, 0, scroll_max)
            "scroll_max": scroll_max,
            # bundle 的 canvas 行没有经典版 9px 黑背板：前置只有 6px、底部 4px
            "cv_top": 6 if use_bundle else 15,
            "cv_bottom": 4 if use_bundle else 2,
            # 世界坐标 → 完整 canvas 像素的缩放（黄点/镜头联动用，与 px() 同款）
            "sx": sx, "sy": sy,
            "bbox_x": bx, "bbox_y": by,
            "w": mm.get("w"), "h": mm.get("h"),
            "cw": cw, "ch": ch,
            "center_x": mm.get("centerX"), "center_y": mm.get("centerY"),
            "mag": mm.get("mag"), "scale": scale,
            "auto": auto, "map_mark": mj.get("mapMark"),
            "portals": portals, "npcs": npcs, "mobs": mobs}


VIEW_W, VIEW_H = 1366, 768      # 客户端画面窗口，也是唯一的导出尺寸


# ── 官方小地图素材（UI.wz/UIWindow2.img/MiniMap + Map.wz/MapHelper.img/minimap）──
# 现在只用怀旧服经典版皮肤：webui/assets/minimap/cls/（分层素材 + marks 标记），
# 素材从游戏内截图 1:1 抠出，_cls_window()/前端 HUD 共用。
MMUI_STATIC = WEBUI / "assets" / "minimap"


_content_pngsize_cache: dict = {}


def _content_bottom(outdir: Path, mj: dict) -> float | None:
    """地面内容（tile/obj 贴图）不透明主体的实际下边缘。

    贴图从 outdir\\img 的 PNG 读（cls/nx 两条管线产物同构），下缘按
    「alpha>128 的像素覆盖率 ≥50% 的最后一行」算——很多地面瓦片（岩山
    enH1 这类）底下几行是稀疏毛边，按整张贴图高算会把这些锯齿缝也算进
    视窗，贴到最底还是从毛边缝里透出一条天空蓝。
    无 VR 地图的视窗下边界钳制用：客户端兜底「最低 foothold +100」的 100px
    是留给地面贴图厚度的余量，但有的图（101030400 东部岩山）最低 foothold
    就在贴图行边上，+100 会把视窗推到地面贴图下面，露出一条游戏里根本
    看不到的天空蓝。"""
    sizes = _content_pngsize_cache.setdefault(str(outdir), {})
    bottom = None
    for L in mj.get("layers", []):
        for e in list(L.get("tile", [])) + list(L.get("obj", [])):
            img = e.get("img")
            if not img:
                continue
            h = sizes.get(img)
            if h is None:
                p = outdir / "img" / img
                try:
                    import numpy as np
                    from PIL import Image
                    a = np.asarray(Image.open(p).convert("RGBA").getchannel("A"))
                    # 视窗下边界要落在「整行每个像素都不透明」的行上：
                    # 岩山 enH1 这类瓦片底缘是稀疏毛刺，刺之间的缝隙柱往上
                    # 延伸十几 px，行覆盖率 50%/95% 的中间阈值都堵不住——
                    # 贴到最底还是会从缝里透蓝。逐级回退防全半透明贴图。
                    cov = (a > 128).mean(axis=1)          # 每行不透明覆盖率
                    solid = np.flatnonzero(cov >= 0.999)
                    if not solid.size:
                        solid = np.flatnonzero(cov >= 0.95)
                    if not solid.size:
                        solid = np.flatnonzero(cov >= 0.5)
                    h = int(solid[-1]) + 1 if solid.size else 0
                except Exception:          # noqa: BLE001
                    h = 0
                sizes[img] = h
            b = float(e.get("y", 0)) - float(e.get("oy", 0)) + h
            bottom = b if bottom is None else max(bottom, b)
    return bottom


def _view_origin(view: tuple | None, minx: float, miny: float,
                 bw: float, bh: float) -> tuple[int, int]:
    """导出窗口左上角的世界坐标：按传入值夹在地图内，缺省取地图正中。

    地图比窗口还小就居中（窗口四周留空），拖动/传值都不会把窗口推出地图。
    """
    if view:
        vx, vy = float(view[0]), float(view[1])
    else:
        vx = minx + (bw - VIEW_W) / 2
        vy = miny + (bh - VIEW_H) / 2
    vx = minx + (bw - VIEW_W) / 2 if bw <= VIEW_W else min(max(vx, minx), minx + bw - VIEW_W)
    vy = miny + (bh - VIEW_H) / 2 if bh <= VIEW_H else min(max(vy, miny), miny + bh - VIEW_H)
    return round(vx), round(vy)


def _map_vr(outdir: Path, mj: dict) -> dict | None:
    """这张图的可视范围（世界坐标）：客户端 MapInfo.cpp 读 info 的
    VRLeft/Right/Top/Bottom，相机永远钳在里面（Camera.cpp:58-66）。

    没配 VR 时的兜底不是裸 foothold 包围盒——客户端 Footholdtree.cpp:91-92 是
    walls=(左+25,右-25)、borders=(顶-300,底+100)：地面贴图在最低 foothold 下面
    还有约 100px 厚度，不加余量窗口底边正好钳在 foothold 线上，地面边缘被切掉
    （玩家实测 102020200）。
    """
    info = mj.get("info") or {}
    try:
        return {"left": int(info["VRLeft"]), "right": int(info["VRRight"]),
                "top": int(info["VRTop"]), "bottom": int(info["VRBottom"])}
    except (KeyError, TypeError, ValueError):
        pass
    if not mj.get("foothold"):
        return None
    xs = [v for f in mj["foothold"] for v in (f["x1"], f["x2"])]
    ys = [v for f in mj["foothold"] for v in (f["y1"], f["y2"])]
    # 下边界：foothold+100（客户端兜底）与地面贴图实际下边缘取较小——
    # +100 的余量是给「贴图比最低 foothold 低一大截」的图的，最低
    # foothold 就贴着贴图边的图（101030400 岩山）会把视窗推进地面
    # 下面的天空里，游戏里视角到不了那里。
    # 保险：最多钳到最低 foothold+10，最低平台本身永远得进视窗
    # （+10 而不是 +20：岩山这类图的内容下缘只比 foothold 低 16px，
    # 给多了又把视窗推进毛边缝里）
    bot = max(ys) + 100
    cb = _content_bottom(outdir, mj)
    if cb is not None:
        bot = min(bot, cb)
    bot = max(bot, max(ys) + 10)
    return {"left": min(xs) + 25, "right": max(xs) - 25,
            "top": min(ys) - 300, "bottom": bot}


def _modern_back_payload(outdir: Path, backs: list, R, ground_y: int) -> tuple[list, str | None]:
    """把现代服背景转换成前端可直接绘制的独立资产；经典 back 原样保留。"""
    store = R.ModernTexStore([str(outdir / "img")])
    asset_dir = outdir / "modern_bg" / "img"
    asset_prefix = _res_url(asset_dir)
    payload: list[dict] = []
    sky: str | None = None
    for slot, b in enumerate(backs):
        if not b.get("img"):
            continue
        name = str(b["img"])
        path = asset_dir / name
        if not path.exists():
            asset_dir.mkdir(parents=True, exist_ok=True)
            tex = store.get(name)
            if tex is None:
                continue
            tex.save(path)
        payload.append({**b,
                        "slot": int(b.get("slot", slot)),
                        "ox": float(b.get("ox", 0)),
                        "oy": float(b.get("oy", 0)),
                        "url": f"{asset_prefix}/{name}?v={int(path.stat().st_mtime)}"})
    payload.sort(key=lambda b: int(b.get("slot", 0)))
    return payload, sky


def _map_export_inner(ws: Path, mid: str, preview: bool, mobs: bool, density: int,
                      view: tuple | None, visited: set,
                      seed: str | None = None,
                      outdir: Path | None = None, mj: dict | None = None,
                      no_bg: bool = False,
                      drops: bool = False,
                      players: bool = False,
                      modern_bg: bool = False,
                      cls: bool = False) -> dict:
    root = CACHE if preview else EXPORTS
    if outdir is None:
        outdir = (root / "map" / mid) if preview else (EXPORTS / "maps" / mid)
    else:
        try:                  # cls 大图库在 .cache 下：URL/小地图按目录真实归属算
            outdir.relative_to(CACHE)
            root = CACHE
        except ValueError:
            root = EXPORTS
    if mj is None:
        mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
    # 无背景版单独一个文件名：预览图是按文件是否存在来复用的，
    # 两种版本共用一个名字会互相命中缓存
    png = outdir / ("preview_nobg.png" if no_bg else "preview.png")
    size = _render_preview(outdir, png, no_bg=no_bg, modern_bg=modern_bg)
    if preview and no_bg:
        # 前端底图只用无背景版（背景由视差层现画），先让页面拿到它。
        # 带背景整图只在放大查看等场景用，后台补渲染即可，不该阻塞首次点击。
        full_png = outdir / "preview.png"
        def _warm_full_preview() -> None:
            try:
                _render_preview(outdir, full_png, no_bg=False,
                                modern_bg=modern_bg)
            except Exception:
                pass
        threading.Thread(target=_warm_full_preview, daemon=True).start()
    life = [l for l in mj.get("life", []) if l.get("type") == "m"]
    kinds = sorted({str(l.get("id", "")).lstrip("0") for l in life})
    mobnx = _nx_dir() / "Mob.nx"
    meta = {m["id"]: m for m in mob_meta(mobnx)} if mobnx.exists() else {}
    # 怪物等级（推荐等级用）：meta 已被 mobstats/boss 参照表补齐；不在 Mob.nx 里的
    # 怪再直接查服务端数值表
    _st = _mob_stat_table()

    def _kind_lv(k: str) -> int:
        lv = meta.get(k, {}).get("level") or 0
        if lv <= 0 and k in _st:
            lv = _st[k][0]
        return lv
    # 刷怪点叠加：overlay 必须和渲染实际用的一致（render_file pad=40、1:1 不缩放）
    R = _render_mod()
    modern_ground_y = R.modern_horizon_y(mj) if modern_bg else None
    minx, miny, bw, bh = R.map_bounds(mj)
    minx -= 40; miny -= 40; bw += 80; bh += 80
    s = 1.0                      # 1:1 真实尺寸
    points = [{"id": (k := str(l.get("id", "")).lstrip("0")),
               "x": float(l.get("x", 0)),
               # 客户端同款落地：y 只是出生参考点，真正站的是 cy（fh 指向的地面 y）
               "y": float(l.get("cy") if l.get("fh") and l.get("cy") is not None else l.get("y", 0)),
               "fh": int(l.get("fh") or 0),
               # rx0/rx1 是客户端给这只怪划定的巡逻区间（随机摆怪用）
               "rx0": (float(l["rx0"]) if l.get("rx0") is not None else None),
               "rx1": (float(l["rx1"]) if l.get("rx1") is not None else None),
               "name": meta.get(k, {}).get("name") or mob_names().get(k) or "",
               "lv": _kind_lv(k),
               "tier": meta.get(k, {}).get("tier", "normal")}
              for l in life]
    vr = _map_vr(outdir, mj)
    result = {"dir": str(outdir), "preview": size,
              "no_bg": bool(no_bg),
              "preview_path": str(png),
              "preview_url": _res_url(png),
              "life_count": len(life),
              "life_kinds": [{"id": k,
                              "name": meta.get(k, {}).get("name") or mob_names().get(k) or "",
                              "lv": _kind_lv(k),
                              "hp": (meta.get(k, {}).get("hp")
                                     if (meta.get(k, {}).get("hp") or 0) > 0
                                     else (_st[k][1] if k in _st else 0)),
                              "tier": meta.get(k, {}).get("tier", "normal")} for k in kinds],
              # 推荐等级 = 本图自然刷新怪的等级区间（数值来自服务端表；
              # 后期版本图服务端没实装，取不到就为 null，前端不显示）
              "mob_lv": ([min(lvs), max(lvs)]
                         if (lvs := [v for v in map(_kind_lv, kinds) if v > 0]) else None),
              "footholds": len(mj.get("foothold", [])),
              "ladders": len(mj.get("ladderRope", [])),
              "overlay": {"minx": minx, "miny": miny, "s": s,
                          "w": round(bw * s), "h": round(bh * s)},
              "vr": vr,
              "life_points": points,
              "npc_points": [
                  {"id": str(l.get("id", "")).lstrip("0"),
                   "x": float(l.get("x", 0)),
                   "y": float(l.get("cy") if l.get("fh") and l.get("cy") is not None
                              else l.get("y", 0))}
                  for l in mj.get("life", []) if l.get("type") == "n"],
              # 大地图传送门叠加只画 pt=2（游戏里可见的传送口）；pt=0 是出生点
              "portal_points": [
                  {"pn": p.get("pn", ""), "x": float(p.get("x", 0)),
                   "y": float(p.get("y", 0)), "tm": p.get("tm", ""),
                   "tn": p.get("tn", "")}
                  for p in mj.get("portal", []) if p.get("pt") == 2],
              # 全部地面段 [x1,y1,x2,y2]：前端随机摆怪时做贴地插值
              "foothold_segs": [[f["x1"], f["y1"], f["x2"], f["y2"]]
                                for f in mj.get("foothold", [])],
              # 绳梯段 [x,y1,y2,l]：l=1 梯子 / 0 绳子（都是垂直的，x 单值）
              "ladder_rope": [[lr["x"], lr["y1"], lr["y2"], lr.get("l", 0)]
                              for lr in mj.get("ladderRope", [])]}
    # 背景层元数据：前端按客户端视差公式把 back 画成屏幕空间层（跟镜头走）。
    # 图片文件在导出目录 img/ 下，直接用 /preview/ 或 /exports/ 静态路由取
    img_prefix = _res_url(outdir / "img")
    back_rows = mj.get("back", [])
    if modern_bg:
        back_rows = sorted(back_rows, key=lambda b: int(b.get("slot", 0)))
    result["back"] = [{**b, "url": f"{img_prefix}/{b['img']}"}
                      for b in back_rows if b.get("img")]
    if modern_bg:
        modern_back, modern_sky = _modern_back_payload(
            outdir, mj.get("back", []), R, modern_ground_y)
        result["modern_bg"] = True
        result["modern_back"] = modern_back
        if modern_sky:
            result["modern_sky"] = modern_sky
    # 导出图带怪物：把怪沿地面随机散布合成进预览图（preview_mobs.png）
    use_seed = str(seed) if seed else f"{mid}:{random.randrange(1 << 30):x}"
    places: list[dict] = []
    if mobs and life:
        mob_base, mob_nobg = png, no_bg
        if not preview and not no_bg:
            # 窗口导出的背景由视差公式现画（下面）：怪物必须合成在没烤背景的
            # nobg 底图上，否则烤死的背景会跟现画的视差层叠成两层
            mob_base = outdir / "preview_nobg.png"
            _render_preview(outdir, mob_base, no_bg=True)
            mob_nobg = True
        mob_png, places = _composite_mobs(ws, outdir, mj, mob_base, use_seed,
                                          density=max(1, min(10, int(density or 1))),
                                          no_bg=mob_nobg, cls=cls)
        if mob_png is not None:
            result["preview_path"] = str(mob_png)
            result["preview_url"] = _res_url(mob_png)
            result["mobs"] = True
    # 掉落物合成：只掉本图有的怪的掉落表里的东西，掉落点跟刷怪点走。
    # 没开 mobs 也能单独开 drops（底图用普通预览）。
    if drops and life:
        # 窗口导出 + 要背景：与 mobs 同款——掉落必须撒在没烤背景的 nobg 底图上，
        # 视窗裁剪时透出下面现画的视差背景；带怪时底图已是 mobs 合成结果（nobg）
        if not preview and not no_bg and not result.get("mobs"):
            drop_base = outdir / "preview_nobg.png"
            _render_preview(outdir, drop_base, no_bg=True)
        else:
            drop_base = Path(result.get("preview_path") or png)
        # 底图是透明版（mobs_nobg / no_bg 预览）时掉落也必须保 alpha：
        # 窗口导出靠 alpha_composite 把透明区透给现画的视差背景
        drop_png, drop_places = _composite_drops(
            outdir, mj, drop_base, use_seed,
            no_bg=no_bg or "nobg" in drop_base.stem)
        if drop_png is not None:
            result["preview_path"] = str(drop_png)
            result["preview_url"] = _res_url(drop_png)
            result["drops"] = True
            result["drop_places"] = drop_places
    # 随机玩家合成：1~5 个随机外观的玩家站到地面上（页面叠加层同规则，
    # 名字一起画进图）。底图规则与 drops 一致——窗口导出必须落在 nobg 底图上。
    if players:
        if not preview and not no_bg and not result.get("mobs"):
            pl_base = outdir / "preview_nobg.png"
            _render_preview(outdir, pl_base, no_bg=True)
        else:
            pl_base = Path(result.get("preview_path") or png)
        pl_png, pl_places = _composite_players(
            outdir, mj, pl_base, use_seed,
            no_bg=no_bg or "nobg" in pl_base.stem)
        if pl_png is not None:
            result["preview_path"] = str(pl_png)
            result["preview_url"] = _res_url(pl_png)
            result["players"] = True
            result["player_places"] = pl_places
    # 导出 = 客户端那个固定 1366×768 的画面窗口（预览模式输出整张 1:1 地图，供页面叠窗口用）
    if not preview:
        from PIL import Image
        vx, vy = _view_origin(view, minx, miny, bw, bh)
        # 再钳进 VR（客户端 Camera.cpp:58-66 视窗永远在 VR 里）：直传 API/CLI
        # 的 view 不再能落到游戏里到不了的地方（如岩山无 VR 图兜底边界下面的
        # 天空）。VR 比窗口还小的维度居中，与 _view_origin 同款规则。
        if vr:
            if vr["right"] - vr["left"] >= VIEW_W:
                vx = min(max(vx, vr["left"]), vr["right"] - VIEW_W)
            else:
                vx = (vr["left"] + vr["right"] - VIEW_W) / 2
            if vr["bottom"] - vr["top"] >= VIEW_H:
                vy = min(max(vy, vr["top"]), vr["bottom"] - VIEW_H)
            else:
                vy = (vr["top"] + vr["bottom"] - VIEW_H) / 2
        left, top = round(vx - minx), round(vy - miny)
        canvas = Image.new("RGBA", (VIEW_W, VIEW_H),
                           (0, 0, 0, 0) if no_bg else (16, 18, 24, 255))
        base_png = outdir / "preview_nobg.png"
        if not no_bg:
            # 背景照客户端 MapBackgrounds::draw 现画：焦点 = 视窗中心的世界坐标。
            # 背景是屏幕空间层跟镜头走，不能再从烤死背景的全图上裁
            _render_preview(outdir, base_png, no_bg=True)
            tex_store = (R.ModernTexStore([str(outdir / "img")])
                         if modern_bg else R.TexStore([str(outdir / "img")]))

            def _draw_view_backs(front: int) -> None:
                if modern_bg:
                    R.draw_modern_backs_view(canvas, mj.get("back", []), tex_store,
                                             vx + VIEW_W / 2, vy + VIEW_H / 2,
                                             VIEW_W, VIEW_H, front=front,
                                             ground_y=modern_ground_y)
                else:
                    R.draw_backs_view(canvas, mj.get("back", []), tex_store,
                                      vx + VIEW_W / 2, vy + VIEW_H / 2,
                                      VIEW_W, VIEW_H, front=front)

            _draw_view_backs(0)
        # 窗口底图：带怪/带掉落/带玩家用合成结果（已在 nobg 底图上），否则就是 nobg 底图
        src_path = (Path(result["preview_path"])
                    if (result.get("mobs") or result.get("drops")
                        or result.get("players")) else base_png)
        src = Image.open(src_path).convert("RGBA")
        # 窗口可以超出地图边界（小图/边缘），只贴交集，其余留空
        sx0, sy0 = max(0, left), max(0, top)
        sx1 = min(src.width, left + VIEW_W)
        sy1 = min(src.height, top + VIEW_H)
        if sx1 > sx0 and sy1 > sy0:
            # 必须 alpha_composite：底图是无背景版，透明区域不能把下面
            # 现画的视差背景层擦掉（paste 会连 alpha 一起覆盖成透明黑）
            canvas.alpha_composite(src.crop((sx0, sy0, sx1, sy1)), (sx0 - left, sy0 - top))
        if not no_bg:
            _draw_view_backs(1)
        out_png = outdir / ("window_nobg.png" if no_bg else "window.png")
        canvas.convert("RGBA" if no_bg else "RGB").save(out_png)
        result["preview"] = {"w": VIEW_W, "h": VIEW_H}
        result["preview_path"] = str(out_png)
        result["preview_url"] = _res_url(out_png)
        result["window"] = {"x": vx, "y": vy, "w": VIEW_W, "h": VIEW_H,
                            "px": {"x": left, "y": top}}
        # 叠加层坐标系改成以窗口左上角为原点，圆点/立绘在窗口图上照样对准
        result["overlay"] = {"minx": vx, "miny": vy, "s": 1.0,
                             "w": VIEW_W, "h": VIEW_H}

    # 游戏内小地图（miniMap canvas + 客户端同款标记换算），Web UI / AI 都能用
    result["name"] = mj.get("name", "")
    result["street_name"] = mj.get("streetName", "")
    result["minimap"] = _minimap_payload(outdir, root, mj, meta)
    return result


def _cls_window(img: "Image", street: str = "", name: str = "",
                cv_top: int = 15, cv_bottom: int = 2) -> "Image":
    """合成经典版小地图窗口（怀旧服客户端样式，素材从游戏内截图 1:1 抠出）。

    结构（101030400 游戏截图 + canvas 127×134 模板匹配 err1.9 实测）：
    白底标题栏(20px) → 浅蓝名字条(46px，太阳图章+黑字，底 3 行浅色渐变) →
    canvas 行 → 渐变底条(14px)；最右另有 1px 半透明阴影列(~50% 黑)。
    canvas 行经典版 = cv_top15(蓝线1+渐变5+背板9) + canvas + 2；
    怀旧服 bundle = cv_top6(蓝线1+渐变5，无 9px 黑背板) + canvas + 4 ——
    逐像素量游戏截图 canvas 可视区 108px，后端 payload 给 cv_top/cv_bottom。
      window_width = max(143, 48+max(区域名宽,地图名宽)+10, canvas宽+2)
      canvas_x     = max(1, (window_width-canvas宽)/2)    # 右边距比左边距小
    左外沿 4 列 = 浅灰184|灰线102|白|蓝线（各带同位）；右缘 2 列 = 蓝线|白。
    MaxMap/c 背板 = 黑 ~65% 半透明、铺满整个内窗（canvas 透明天空与空白区同色，
    合成到画面上时透出场景，和游戏内一致）。img 是已画好标记的 canvas RGBA 图。
    """
    from PIL import Image, ImageDraw, ImageFont
    cw, chh = img.size
    C = MMUI_STATIC / "cls"
    try:                                      # 客户端字体是 12px 宋体位图字
        f = ImageFont.truetype("C:/Windows/Fonts/simsun.ttc", 12)
    except Exception:                         # noqa: BLE001
        f = None
    _m = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    def tw(s: str) -> float:
        if not s:
            return 0
        try:
            return _m.textlength(s, font=f)
        except Exception:                     # noqa: BLE001
            return len(s) * 12

    winW = int(max(143, 48 + max(tw(street), tw(name)) + 10, cw + 2))
    ox = max(1, (winW - cw) // 2)
    rowh = cv_top + chh + cv_bottom            # 前置装饰 + canvas + 底部背板
    winH = 20 + 46 + rowh + 14
    win = Image.new("RGBA", (winW + 1, winH), (0, 0, 0, 0))   # +1 = 右侧阴影列
    # 顶条：左段贴左、右段贴右（71px，已去掉烤进场景的最右列）、中间补渐变
    tb = Image.new("RGBA", (winW, 20), (255, 255, 255, 255))
    tb.alpha_composite(Image.open(C / "tb-left.png").convert("RGBA"), (0, 0))
    tb.alpha_composite(Image.open(C / "tb-right.png").convert("RGBA"), (winW - 71, 0))
    if winW > 143:
        mid = Image.new("RGBA", (winW - 143, 20))
        d = ImageDraw.Draw(mid)
        grad = [(102, 102, 110), (255, 255, 255), (85, 119, 153),
                (153, 187, 204), (136, 153, 187)]
        for y in range(20):
            c = grad[y] if y < 5 else ((136, 153, 187) if y == 19 else (255, 255, 255))
            d.line([(0, y), (mid.width, y)], fill=c + (255,))
        tb.alpha_composite(mid, (72, 0))
    win.alpha_composite(tb, (0, 0))
    # 名字条：图章（38×38 凹框+太阳，游戏实测 @ (7,3)）+ 两行黑字（带 1px 白投影）
    nb = Image.new("RGBA", (winW, 46), (153, 187, 204, 255))
    d = ImageDraw.Draw(nb)
    for y, c in ((43, (187, 204, 221)), (44, (204, 221, 221)), (45, (187, 204, 221))):
        d.line([(4, y), (winW - 3, y)], fill=c + (255,))
    nb.alpha_composite(Image.open(C / "mark-sun.png").convert("RGBA"), (7, 3))
    if street:
        d.text((52, 7), street, fill=(255, 255, 255, 255), font=f)
        d.text((51, 6), street, fill=(0, 0, 0, 255), font=f)
    if name:
        d.text((52, 25), name, fill=(255, 255, 255, 255), font=f)
        d.text((51, 24), name, fill=(0, 0, 0, 255), font=f)
    _edge_cols(d, winW, 0, 45)                # 左外沿 4 列 + 右缘 2 列
    win.alpha_composite(nb, (0, 20))
    # canvas 行：背板(黑~65% 半透明)铺满内窗 → 顶蓝线 → 5px 浅色渐变 →
    # 左右同位边列 → canvas 1:1 @ (ox, cv_top)；bundle 模式 cv_top=6（无 9px 背板）
    row = Image.new("RGBA", (winW, rowh), (0, 0, 0, 0))
    d = ImageDraw.Draw(row)
    d.rectangle([7, 6, winW - 4, rowh - 1], fill=(0, 0, 0, 166))
    d.line([(4, 0), (winW - 3, 0)], fill=(85, 119, 153, 255))
    for y, c in ((1, (204, 204, 204)), (2, (187, 187, 187)), (3, (204, 204, 204)),
                 (4, (238, 238, 238)), (5, (255, 255, 255))):
        d.line([(4, y), (winW - 3, y)], fill=c + (255,))
    for x in (4, 5, 6):                       # 左白衬条（蓝线/渐变行除外）
        d.line([(x, 6), (x, rowh - 1)], fill=(255, 255, 255, 255))
    _edge_cols(d, winW, 0, rowh - 1)
    row.alpha_composite(img, (ox, cv_top))
    win.alpha_composite(row, (0, 66))
    # 底条（143×14 素材 = 游戏截图 y248..261 1:1，含左右圆角；宽窗整体拉伸）
    win.alpha_composite(Image.open(C / "bottom.png").convert("RGBA").resize((winW, 14)), (0, winH - 14))
    # 最右 1px 半透明阴影列（实测 ~50% 黑，盖在场景上）
    d = ImageDraw.Draw(win)
    d.line([(winW, 0), (winW, winH - 1)], fill=(0, 0, 0, 128))
    return win


def _edge_cols(d: "ImageDraw", winW: int, y0: int, y1: int) -> None:
    """窗口纵向边列（名字条/canvas 行共用，照游戏截图 1:1）：
    左外沿 4 列 = 浅灰184|灰线102|白|蓝线；右缘 2 列 = 蓝线|白。"""
    for x, c in ((0, (184, 184, 184)), (1, (102, 102, 110)), (2, (255, 255, 255)),
                 (3, (85, 119, 153)), (winW - 2, (85, 119, 153)), (winW - 1, (255, 255, 255))):
        d.line([(x, y0), (x, y1)], fill=c + (255,))


def _minimap_composite(export: dict, out: Path, zoom: int = 2) -> Path:
    """画出完整经典版小地图窗口（框体+canvas+经典标记）→ PNG。

    框体 = 怀旧服客户端样式（webui/assets/minimap/cls 分层素材），
    标记 = MapHelper.img/minimap 经典版精灵（portal 8×8 / npc 4×7；经典版
    不画怪物标记）。canvas 背板半透明 → 导出 RGBA，叠加到别的画面上时
    透出底图（和游戏内一致）。先按 1x 原生布局合成，再整窗 NEAREST 放大 zoom 倍。
    """
    from PIL import Image
    mm = export.get("minimap")
    if not mm:
        raise CliError("这张图没有 miniMap（hideMinimap=1 或该版本数据缺失）", 1)
    if not (MMUI_STATIC / "cls" / "tb-left.png").is_file():
        raise CliError("经典版小地图素材缺失（webui/assets/minimap/cls）", 1)
    img = Image.open(mm["img_file"]).convert("RGBA")
    # bundle 模式：静态导出没有「当前人物位置」，用后端给的底部对齐兜底镜头
    # 裁一帧 view_h 高的视口；标记坐标是完整 canvas 坐标，画之前扣掉镜头偏移。
    off_y = int(mm.get("crop_y") or 0)
    marker_offset = int(mm.get("marker_top_offset_px") or 0)
    if mm.get("src") == "bundle" and mm.get("view_h"):
        vh = int(mm["view_h"])
        img = img.crop((0, off_y, img.width, min(img.height, off_y + vh)))
    else:
        off_y = 0

    def mark(name: str, x: int, y: int) -> None:
        p = Image.open(MMUI_STATIC / "cls" / "marks" / f"{name}.png").convert("RGBA")
        img.alpha_composite(p, (int(x) - p.width // 2, int(y) - off_y))

    for n in mm.get("npcs", []):
        mark("npc", n["x"], n["y"] + marker_offset)
    for p in mm.get("portals", []):
        mark("portal", p["x"], p["y"] + marker_offset)
    win = _cls_window(img, export.get("street_name", ""), export.get("name", ""),
                      int(mm.get("cv_top", 15)), int(mm.get("cv_bottom", 2)))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if zoom > 1:
        win = win.resize((win.width * zoom, win.height * zoom), Image.NEAREST)
    win.save(out)                                   # 保留 alpha（canvas 背板半透明）
    return out


def c_map_minimap(mid: str, out: str = "", zoom: int = 2,
                  preview: bool = False) -> dict:
    """渲染一张地图的游戏内小地图（canvas + 传送门/刷怪点标记）→ PNG。

    数据走 map-export 的缓存链路（.cache/map/<id>/，二次调用秒回）。
    """
    d = c_map_export(mid, preview=preview)
    target = Path(out) if out else Path(d["dir"]) / "minimap.png"
    mm = d.get("minimap") or {}
    z = max(1, min(8, int(zoom or 2)))
    png = _minimap_composite(d, target, z)
    from PIL import Image as _I
    w, h = _I.open(png).size                 # 窗口实际尺寸（1x 布局 × zoom）
    return {"map": mid,
            "name": d.get("name", ""), "street_name": d.get("street_name", ""),
            "image": str(png),
            "w": w,
            "h": h,
            "zoom": z,
            "portals": len(mm.get("portals", [])),
            "npcs": len(mm.get("npcs", [])),
            "mobs": len(mm.get("mobs", []))}


def cmd_map_minimap(a) -> int:
    d = c_map_minimap(a.id, out=a.out, zoom=a.zoom, preview=a.preview)
    if a.json:
        _out(d, True)
    else:
        nm = f"{d['street_name']} · {d['name']}" if d["name"] else d["map"]
        print(f"小地图 {d['map']}（{nm}）: {d['w']}×{d['h']}（canvas×{d['zoom']}）"
              f" · 传送门 {d['portals']} · NPC {d['npcs']} · 刷怪点 {d['mobs']}")
        print(f"图片: {d['image']}")
    return 0


# ── 寻路数据包（map-pathdata）──────────────────────────────────────────────
# 给「游戏里识别地形 / 绳子 → 自动寻路」用：一次性导出小地图 + 拼接好的整图 +
# 地形(foothold) / 绳梯 / 传送门 / NPC 标注。大图合成真实 NPC 立绘与传送门素材，
# 小地图复用客户端 HUD 标记，坐标与预览小地图同源；所有几何同时给 3 套坐标（世界 / 整图像素 /
# 小地图像素）并写明换算公式，避免下游各自猜坐标系。
PATHDATA_VER = 11


def _map_down_jump_analysis(mj: dict, step: float = 20.0) -> dict:
    """按客户端 FootholdTree 规则计算每段平台的可下跳区间。

    规则来源：mxd_client_source/repo/Gameplay/Physics/FootholdTree.cpp::update_fh
    与 server/pve/src/server/maps/FieldLimit.java::CANNOTJUMPDOWN。
    """
    fhs = [f for f in (mj.get("foothold") or []) if isinstance(f, dict)]
    info = mj.get("info") or {}
    field_limit = int(info.get("fieldLimit") or 0)
    map_forbidden = bool(field_limit & 0x20000)
    floors: list[dict] = []
    bottom = -30000.0
    for f in fhs:
        try:
            x1, y1 = float(f["x1"]), float(f["y1"])
            x2, y2 = float(f["x2"]), float(f["y2"])
        except (KeyError, TypeError, ValueError):
            continue
        bottom = max(bottom, y1, y2)
        if abs(x2 - x1) < 1e-6:
            continue                       # 墙段不进入水平索引，也不能当下方落脚点
        floors.append({
            "id": int(f.get("id") or 0), "layer": f.get("layer"),
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "lo": min(x1, x2), "hi": max(x1, x2),
            "forbid": int(f.get("forbidFallDown") or 0),
        })
    bottom += 100.0                        # FootholdTree::borders.second = botb + 100

    def ground_at(fh: dict, x: float) -> float:
        if abs(fh["y2"] - fh["y1"]) < 1e-6:
            return fh["y1"]
        return fh["y1"] + (fh["y2"] - fh["y1"]) * (x - fh["x1"]) / (fh["x2"] - fh["x1"])

    def below_at(x: float, cur_y: float) -> tuple[dict | None, float]:
        best = None
        comp = bottom
        for fh in floors:
            if fh["lo"] <= x <= fh["hi"]:
                gy = ground_at(fh, x)
                if comp >= gy >= cur_y + 1.0:
                    comp = gy
                    best = fh
        return best, comp

    spans: list[dict] = []
    by_foothold: dict[str, dict] = {}
    for fh in floors:
        # 采样点必须包含所有下方平台在本段上的端点。只按固定 step 抽会漏掉
        # 10~20px 宽的窄平台，导致“实际能跳下去”的 x 区间被误标成不能。
        critical = {fh["lo"], fh["hi"]}
        for other in floors:
            if other is fh:
                continue
            if fh["lo"] <= other["lo"] <= fh["hi"]:
                critical.add(other["lo"])
            if fh["lo"] <= other["hi"] <= fh["hi"]:
                critical.add(other["hi"])
        xs = set(critical)
        edges = sorted(critical)
        for a, b in zip(edges, edges[1:]):
            gap = b - a
            if gap <= 0:
                continue
            xs.add((a + b) / 2.0)
            pieces = max(1, int(math.ceil(gap / max(1.0, step))))
            for j in range(1, pieces):
                xs.add(a + gap * j / pieces)
        sampled_x = sorted(xs)
        rows = []
        for x in sampled_x:
            gy = ground_at(fh, x)
            if map_forbidden:
                can, reason, target, drop = False, "map_forbidden", None, None
            elif fh["forbid"]:
                can, reason, target, drop = False, "foothold_forbidden", None, None
            else:
                target_fh, nextground = below_at(x, gy)
                if target_fh is None:
                    can, reason, target, drop = False, "no_ground_below", None, None
                else:
                    d = nextground - gy
                    if d < 600.0:
                        can, reason, target, drop = True, "ok", target_fh["id"], round(d, 1)
                    else:
                        can, reason, target, drop = False, "drop_too_far", target_fh["id"], round(d, 1)
            rows.append((x, gy, can, reason, target, drop))

        start = 0
        for i in range(1, len(rows) + 1):
            if i == len(rows) or (rows[i][2], rows[i][3], rows[i][4]) != (rows[start][2], rows[start][3], rows[start][4]):
                chunk = rows[start:i]
                mid = chunk[len(chunk) // 2]
                spans.append({
                    "from_fh": fh["id"],
                    "layer": fh["layer"],
                    "x0": round(chunk[0][0], 1), "x1": round(chunk[-1][0], 1),
                    "y0": round(chunk[0][1], 1), "y1": round(chunk[-1][1], 1),
                    "can_down_jump": chunk[0][2], "reason": chunk[0][3],
                    "target_fh": chunk[0][4], "drop": mid[5],
                    "forbid_fall_down": fh["forbid"],
                })
                start = i
        mid = rows[len(rows) // 2]
        by_foothold[str(fh["id"])] = {
            "can_down_jump": mid[2], "reason": mid[3],
            "target_fh": mid[4], "drop": mid[5],
        }

    return {
        "format": "wztoolkit-down-jump-v1",
        "field_limit": field_limit,
        "map_forbidden": map_forbidden,
        "max_drop": 600.0,
        "step": step,
        "floor_count": len(floors),
        "forbidden_floor_count": sum(1 for f in floors if f["forbid"]),
        "can_span_count": sum(1 for s in spans if s["can_down_jump"]),
        "by_foothold": by_foothold,
        "spans": spans,
    }


def _map_spawn_analysis(mj: dict) -> dict:
    """按地图静态 life 表计算每个 foothold 的刷怪点和巡逻覆盖。"""
    fhs: dict[int, dict] = {}
    floor_ids: set[int] = set()
    for f in mj.get("foothold") or []:
        try:
            fid = int(f.get("id") or 0)
            x1, x2 = float(f["x1"]), float(f["x2"])
        except (KeyError, TypeError, ValueError):
            continue
        fhs[fid] = f
        if abs(x2 - x1) >= 1e-6:
            floor_ids.add(fid)

    direct: dict[int, set[str]] = {}
    patrol: dict[int, set[str]] = {}
    mobs = [l for l in (mj.get("life") or []) if l.get("type") == "m"]

    for life in mobs:
        try:
            start = int(life.get("fh") or 0)
        except (TypeError, ValueError):
            continue
        if start not in fhs:
            continue
        mid = str(life.get("id") or "").lstrip("0") or "0"
        direct.setdefault(start, set()).add(mid)

        x = float(life.get("x") or 0)
        rx0, rx1 = life.get("rx0"), life.get("rx1")
        if rx0 is not None and rx1 is not None:
            range_x0, range_x1 = sorted((float(rx0), float(rx1)))
        else:
            range_x0 = range_x1 = x

        stack = [start]
        seen: set[int] = set()
        while stack:
            fid = stack.pop()
            if fid in seen or fid not in fhs:
                continue
            seen.add(fid)
            fh = fhs[fid]
            try:
                x1, x2 = float(fh["x1"]), float(fh["x2"])
            except (KeyError, TypeError, ValueError):
                continue
            if abs(x2 - x1) < 1e-6:
                continue                       # 墙段不参与怪物巡逻
            lo, hi = sorted((x1, x2))
            if fid == start or (hi >= range_x0 and lo <= range_x1):
                patrol.setdefault(fid, set()).add(mid)
            for nxt in (fh.get("prev"), fh.get("next")):
                try:
                    nxt_id = int(nxt or 0)
                except (TypeError, ValueError):
                    continue
                if nxt_id and nxt_id not in seen:
                    stack.append(nxt_id)

    ordered_floors = sorted(floor_ids)
    by_foothold: dict[str, dict] = {}
    for fid in sorted(fhs):
        direct_ids = sorted(direct.get(fid, set()))
        patrol_ids = sorted(patrol.get(fid, set()))
        by_foothold[str(fid)] = {
            "direct_mob_spawn": bool(direct_ids),
            "patrol_covered": bool(patrol_ids),
            "mob_ids": sorted(set(direct_ids) | set(patrol_ids)),
        }

    direct_fhs = [fid for fid in ordered_floors if direct.get(fid)]
    patrol_fhs = [fid for fid in ordered_floors if patrol.get(fid)]
    no_direct = [fid for fid in ordered_floors if not direct.get(fid)]
    no_spawn = [fid for fid in ordered_floors if not patrol.get(fid)]
    summary = {
        "life_count": len(mobs),
        "floor_count": len(ordered_floors),
        "direct_spawn_count": len(direct_fhs),
        "patrol_covered_count": len(patrol_fhs),
        "no_spawn_count": len(no_spawn),
        "direct_spawn_footholds": direct_fhs,
        "patrol_covered_footholds": patrol_fhs,
        "no_direct_spawn_footholds": no_direct,
        "no_spawn_footholds": no_spawn,
        "mob_ids": sorted({mob_id for ids in patrol.values() for mob_id in ids}),
    }
    return {"by_foothold": by_foothold, "summary": summary}


def c_map_pathdata(mid: str, cls: bool = False, out: str = "") -> dict:
    """导出当前地图的寻路数据包 → .exports/pathdata/mod|cls/<id>/。

    产物：
      fullmap.png            透明底整图（1:1，不含 back 层）+ 真实 NPC 立绘/传送门素材
      minimap.png            小地图 canvas + 客户端同款传送门(蓝圈)/NPC(绿点)标记
      minimap_mask.png       小地图静态地形遮罩（白=不透明地形，黑=透明动态区）
      annotations.json       全部标注 + 三套坐标 + 换算公式（foothold 带
                             id/prev/next/layer 拓扑、forbidFallDown、
                             可下跳区间/目标下层平台/落差、绳梯类型、传送门目标）
    """
    from PIL import Image

    mid = str(mid).strip()
    d = c_map_export(mid, preview=True, cls=bool(cls), no_bg=True)
    cache_dir = Path(d["dir"])
    mj = json.loads((cache_dir / "map.json").read_text(encoding="utf-8"))
    down_jump = _map_down_jump_analysis(mj)
    spawn_analysis = _map_spawn_analysis(mj)
    mm = d.get("minimap") or {}
    ov = d["overlay"]
    s = float(ov.get("s") or 1.0)
    minx, miny = float(ov["minx"]), float(ov["miny"])

    source = "cls" if cls else "mod"
    outdir = Path(out) if out else EXPORTS / "pathdata" / source / mid
    outdir.mkdir(parents=True, exist_ok=True)

    for stale in ("fullmap.png", "fullmap_nobg.png", "fullmap_bare.png",
                  "minimap_canvas.png", "minimap_mask.png"):
        (outdir / stale).unlink(missing_ok=True)

    def w2f(x, y):
        """世界坐标 → 整图 PNG 像素（render_file 画布 = map_bounds 外扩 pad40，1:1）。"""
        return (round((float(x) - minx) * s, 1), round((float(y) - miny) * s, 1))

    mm_file = Path(mm.get("img_file") or "")
    has_mm = bool(mm.get("img_file")) and mm_file.is_file()
    if has_mm:
        mcx, mcy = float(mm.get("center_x") or 0), float(mm.get("center_y") or 0)
        msc = float(mm.get("scale") or 1) or 1.0
        msx, msy = float(mm.get("sx") or 1), float(mm.get("sy") or 1)
        mbx, mby = float(mm.get("bbox_x") or 0), float(mm.get("bbox_y") or 0)

        def w2m(x, y):
            """世界坐标 → 小地图 PNG 像素（_minimap_payload / 预览 HUD 唯一映射）。"""
            return _minimap_xy(mm, x, y)
    else:
        def w2m(x, y):
            return None

    # ── 图片：只输出带标记的大地图 / 小地图，不再附带无标记底图 ────────────
    files: dict[str, str] = {}
    full_src = cache_dir / "preview_nobg.png"
    mm_src = mm_file if has_mm else None

    im_size = {"w": ov["w"], "h": ov["h"]}
    if full_src.is_file():
        with Image.open(full_src) as _im:
            im_size = {"w": _im.width, "h": _im.height}
    mm_size = None
    if mm_src:
        with Image.open(mm_src) as _im:
            mm_size = {"w": _im.width, "h": _im.height}

    # ── 标注：世界坐标为主，附整图 / 小地图像素 ────────────────────────────
    FH = []
    for f in mj.get("foothold", []):
        try:
            x1, y1 = float(f["x1"]), float(f["y1"])
            x2, y2 = float(f["x2"]), float(f["y2"])
        except (KeyError, TypeError, ValueError):
            continue
        a, b = w2f(x1, y1), w2f(x2, y2)
        e = {"id": f.get("id"), "prev": f.get("prev"), "next": f.get("next"),
             "layer": f.get("layer"),
             "forbidFallDown": int(f.get("forbidFallDown") or 0),
             "down_jump": down_jump["by_foothold"].get(str(f.get("id"))),
             "spawn": spawn_analysis["by_foothold"].get(str(f.get("id"))),
             "world": [x1, y1, x2, y2],
             "fullmap_px": [a[0], a[1], b[0], b[1]],
             # 线段没有面积，给检测框留 ±2px（约定值，不是素材边界）
             "bbox_world": [min(x1, x2) - 2, min(y1, y2) - 2,
                            max(x1, x2) + 2, max(y1, y2) + 2],
             "bbox_fullmap_px": [min(a[0], b[0]) - 2, min(a[1], b[1]) - 2,
                                 max(a[0], b[0]) + 2, max(a[1], b[1]) + 2]}
        m1, m2 = w2m(x1, y1), w2m(x2, y2)
        if m1:
            e["minimap_px"] = [m1[0], m1[1], m2[0], m2[1]]
            e["bbox_minimap_px"] = [min(m1[0], m2[0]) - 1, min(m1[1], m2[1]) - 1,
                                    max(m1[0], m2[0]) + 1, max(m1[1], m2[1]) + 1]
        FH.append(e)

    LR = []
    for r in mj.get("ladderRope", []):
        try:
            x = float(r["x"])
            y1, y2 = float(r["y1"]), float(r["y2"])
        except (KeyError, TypeError, ValueError):
            continue
        lad = int(r.get("l") or 0) == 1
        pad = 14.0 if lad else 7.0          # WZ 只给中心线，检测框半宽是约定值
        a, b = w2f(x, y1), w2f(x, y2)
        e = {"type": "ladder" if lad else "rope",
             "world": [x, min(y1, y2), max(y1, y2)],
             "fullmap_px": [a[0], min(a[1], b[1]), max(a[1], b[1])],
             "bbox_pad": pad,
             "bbox_world": [x - pad, min(y1, y2), x + pad, max(y1, y2)],
             "bbox_fullmap_px": [a[0] - pad, min(a[1], b[1]), a[0] + pad, max(a[1], b[1])]}
        m1, m2 = w2m(x, y1), w2m(x, y2)
        if m1:
            e["minimap_px"] = [m1[0], min(m1[1], m2[1]), max(m1[1], m2[1])]
            e["bbox_minimap_px"] = [m1[0] - 1, min(m1[1], m2[1]),
                                    m1[0] + 1, max(m1[1], m2[1])]
        LR.append(e)

    PT = []
    for p in mj.get("portal", []):
        try:
            x, y = float(p.get("x") or 0), float(p.get("y") or 0)
        except (TypeError, ValueError):
            continue
        a = w2f(x, y)
        e = {"name": p.get("pn", ""), "pt": p.get("pt"),
             "world": [x, y], "fullmap_px": [a[0], a[1]],
             "target_map": p.get("tm"),
             "target_name": p.get("tmn") or p.get("tn") or ""}
        m1 = w2m(x, y)
        if m1:
            e["minimap_px"] = [m1[0], m1[1]]
        PT.append(e)

    # 怪物刷怪点：沿用 map-export 的结果（已按客户端规则落到 cy 地面，带名字/等级）
    LIFE = []
    for l in d.get("life_points", []):
        try:
            x, y = float(l["x"]), float(l["y"])
        except (KeyError, TypeError, ValueError):
            continue
        a = w2f(x, y)
        e = {"type": "m", "id": l.get("id"), "name": l.get("name", ""),
             "lv": l.get("lv"), "rx0": l.get("rx0"), "rx1": l.get("rx1"),
             "fh": int(l.get("fh") or 0),
             "world": [x, y], "fullmap_px": [a[0], a[1]]}
        m1 = w2m(x, y)
        if m1:
            e["minimap_px"] = [m1[0], m1[1]]
        LIFE.append(e)

    # NPC 位置：map-export 只挑了 type=m 的怪，这里直接从 map.json 补齐 type=n，
    # 找 NPC 寻路同样要用；落地规则与刷怪点一致（有 fh 就站 cy）。
    NPCS = []
    for l in mj.get("life", []):
        if l.get("type") != "n":
            continue
        try:
            x = float(l.get("x") or 0)
            y = float(l.get("cy") if l.get("fh") and l.get("cy") is not None
                      else l.get("y", 0))
        except (TypeError, ValueError):
            continue
        a = w2f(x, y)
        e = {"id": str(l.get("id", "")).lstrip("0"),
             "world": [x, y], "fullmap_px": [a[0], a[1]]}
        m1 = w2m(x, y)
        if m1:
            e["minimap_px"] = [m1[0], m1[1]]
        NPCS.append(e)

    # 小地图像素以预览 HUD 的 _minimap_payload 为准：bundle canvas 可能按
    # alpha bbox 裁剪，w2m 已补偏移，这里再对齐一次保证标注与图像同源。
    mm_portals = mm.get("portals", [])
    mm_npcs = mm.get("npcs", [])
    marker_top_offset = int(mm.get("marker_top_offset_px") or 0)
    pi = 0
    for e in PT:
        if e.get("pt") != 2:
            continue
        if pi < len(mm_portals):
            e["minimap_px"] = [mm_portals[pi]["x"], mm_portals[pi]["y"]]
            pi += 1
    for index, e in enumerate(NPCS):
        if index < len(mm_npcs):
            e["minimap_px"] = [mm_npcs[index]["x"], mm_npcs[index]["y"]]
    for e in PT + NPCS:
        q = e.get("minimap_px")
        if q:
            e["minimap_marker_px"] = [q[0], q[1] + marker_top_offset]

    # 小地图标记直接复用客户端 HUD 素材（portal.png 蓝圈 / npc.png 绿点），
    # 与预览小地图完全同款；大图只合成真实 NPC 立绘和传送门素材，不打标记点。
    MARK_FILES = {"portal": MMUI_STATIC / "cls" / "marks" / "portal.png",
                  "npc": MMUI_STATIC / "cls" / "marks" / "npc.png"}

    def draw_client_marks(src, name, points, zoom):
        if not src:
            return
        try:
            with Image.open(src) as im:
                canvas = im.convert("RGBA")
                for x, y, kind in points:
                    with Image.open(MARK_FILES[kind]) as raw:
                        mark = raw.convert("RGBA")
                    if zoom != 1:
                        mark = mark.resize((mark.width * zoom, mark.height * zoom),
                                           Image.NEAREST)
                    left = round(float(x) - mark.width / 2)
                    top = (round(float(y)) if zoom == 1
                           else round(float(y) - mark.height / 2))
                    canvas.paste(mark, (left, top), mark)
                canvas.save(outdir / name)
                files[name] = name
        except OSError:
            pass

    def draw_fullmap_sprites(src):
        """大图合成：真实 NPC 立绘（按 ox/oy 落点）+ 游戏传送门素材。

        传送门沿用预览页画法：90x256 精灵帧，底部对齐传送点再下移 8px；
        取 alpha 总量最大的一帧，导出静态图时视觉上最接近游戏里的发光门。
        """
        if not src:
            return
        sheet = PORTAL_SHEET if PORTAL_SHEET.is_file() else \
            WEBUI / "assets" / "portal" / "portal-sheet.png"
        portal_frame = None
        if sheet.is_file():
            try:
                with Image.open(sheet) as sraw:
                    fw = 90
                    fh = sraw.height
                    count = sraw.width // fw
                    if count > 0:
                        scores = []
                        for i in range(count):
                            alpha = sraw.crop((i * fw, 0, (i + 1) * fw, fh))
                            hist = alpha.getchannel("A").histogram()
                            scores.append((sum(a * n for a, n in enumerate(hist)), i))
                        _, best = max(scores)
                        portal_frame = (sraw.crop((best * fw, 0, (best + 1) * fw, fh))
                                        .convert("RGBA"))
            except OSError:
                portal_frame = None
        try:
            with Image.open(src) as im:
                canvas = im.convert("RGBA")
                for e in NPCS:
                    try:
                        try:
                            ic = c_npc_icon(e["id"], cls=cls)
                        except CliError:
                            if not cls:
                                continue
                            npc_cache = CACHE / "npc" / e["id"].zfill(7)
                            if not npc_cache.is_dir() or not any(npc_cache.rglob("*.png")):
                                continue
                            ic = c_npc_icon(e["id"], cls=False)
                        with Image.open(CACHE / ic["url"].removeprefix("/preview/")) as raw:
                            spr = raw.convert("RGBA")
                        size = (round(ic["w"] * s), round(ic["h"] * s))
                        if size != (spr.width, spr.height):
                            spr = spr.resize(size, Image.Resampling.LANCZOS)
                        px = round(e["fullmap_px"][0] - ic["ox"] * s)
                        py = round(e["fullmap_px"][1] - ic["oy"] * s)
                        canvas.alpha_composite(spr, (px, py))
                    except (CliError, OSError, ValueError, KeyError):
                            continue
                if portal_frame:
                    px = round(portal_frame.width / 2)
                    for e in PT:
                        if e.get("pt") != 2:
                            continue
                        x, y = e["fullmap_px"]
                        canvas.alpha_composite(portal_frame,
                                               (round(x) - px,
                                                round(y) + 8 - portal_frame.height))
                canvas.save(outdir / "fullmap.png")
                files["fullmap.png"] = "fullmap.png"
        except OSError:
            pass

    mm_marks = ([(p["x"], p["y"] + marker_top_offset, "portal")
                 for p in mm_portals]
                + [(n["x"], n["y"] + marker_top_offset, "npc")
                   for n in mm_npcs])
    draw_fullmap_sprites(full_src if full_src.is_file() else None)
    draw_client_marks(mm_src, "minimap.png", mm_marks, 1)
    mm_mask_file = None
    if mm_src:
        cached = CLS_MASKS / f"{mid}.png" if source == "cls" else None
        mask = None
        if cached is not None and cached.is_file():
            try:
                with Image.open(cached) as cached_im:
                    mask = cached_im.convert("L")
            except OSError:
                mask = None
        if mask is None:
            try:
                with Image.open(mm_src) as raw:
                    mask = raw.getchannel("A").point(lambda a: 255 if a >= 128 else 0)
            except (OSError, ValueError):
                mask = None
        if mask is not None:
            mask_file = outdir / "minimap_mask.png"
            mask.convert("L").save(mask_file)
            files["minimap_mask.png"] = "minimap_mask.png"
            mm_mask_file = mask_file
    full_png = outdir / "fullmap.png"
    if not full_png.is_file():
        full_png = None

    files["annotations.json"] = "annotations.json"   # 清单里也包含自己

    counts = {"footholds": len(FH),
              "ladders": sum(e["type"] == "ladder" for e in LR),
              "ropes": sum(e["type"] == "rope" for e in LR),
              "portals": len(PT), "life_points": len(LIFE), "npcs": len(NPCS),
              "down_jump_spans": len(down_jump["spans"]),
              "down_jump_can_spans": down_jump["can_span_count"],
              "direct_spawn_footholds": spawn_analysis["summary"]["direct_spawn_count"],
              "patrol_covered_footholds": spawn_analysis["summary"]["patrol_covered_count"],
              "no_spawn_footholds": spawn_analysis["summary"]["no_spawn_count"]}
    ann = {
        "format": "wztoolkit-pathdata", "version": PATHDATA_VER,
        "map_id": mid, "name": d.get("name", ""),
        "street_name": d.get("street_name", ""),
        "source": "cls" if cls else "nx", "link": d.get("link"),
        "classes": {"foothold": "可站立地面线段", "rope": "绳子攀爬",
                    "ladder": "梯子攀爬", "portal": "传送点",
                    "down_jump": "可/不可向下穿过的地面区间",
                    "spawn": "static monster spawn and patrol coverage"},
        "notes": [
            "世界坐标 y 向下，与 WZ / 客户端一致；foothold 的 prev/next 是相邻线段 id"
            "（0 表示无），layer 是 z 层 —— 建导航图时按 prev/next 连边，绳子/梯子连接不同高度的地面。",
            "下跳规则来自客户端 FootholdTree::update_fh 与服务端 FieldLimit.CANNOTJUMPDOWN："
            "地图 info.fieldLimit 的 0x20000 位整图禁下跳；foothold.forbidFallDown=1 单段禁下跳；"
            "当前 x 正下方必须存在非墙 foothold，且落差 < 600px 才可 ↓+跳 穿过。",
            "down_jump.spans 是按 x 采样合并后的可/不可下跳区间，reason 取值："
            "ok / map_forbidden / foothold_forbidden / no_ground_below / drop_too_far；"
            "footholds[].down_jump 是该段中点的快速摘要。",
            "footholds[].spawn.direct_mob_spawn 表示 life.type=m 是否直接刷在该段；"
            "patrol_covered 表示静态刷怪点的 rx0~rx1 巡逻范围沿 prev/next 地面链是否覆盖该段；"
            "mob_ids 是直接刷怪与巡逻覆盖到的怪物 id 并集。spawn_summary.no_spawn_footholds "
            "列出没有任何静态怪物刷点或巡逻覆盖的非墙 foothold。",
            "bbox_* 里的 ±2 / bbox_pad 只是给检测框留面积：WZ 原始数据是线段 / 中心线，不是方框。",
            "ladders_ropes[].bbox_pad 是约定半宽（梯子 14 / 绳子 7 世界像素），不是精确素材宽度。",
            "portals[].target_map = 999999999 表示出生点 / 无跨图目标；pt=2 是游戏里可见的传送口。",
            "fullmap.png 合成真实 NPC 立绘（按 ox/oy 站位）和游戏传送门素材；"
            "怀旧服缺图的 NPC 只回退读取已转换的 Npc.nx 缓存，不在导出时解包；"
            "minimap.png 叠客户端 HUD 同款传送门(蓝圈)/NPC(绿点)标记；"
            "minimap_mask.png 用 canvas alpha 生成（白=静态地形），比对时跳过天空/背景动态区。",
            "不再输出 fullmap_nobg.png / fullmap_bare.png / minimap_canvas.png 这些底图。",
            "怀旧服 canvas 由数据转换阶段生成的完整 miniMap canvas 按 alpha bbox 1:1 裁出；"
            "preview HUD、minimap.png 与 minimap_px 共用 _minimap_xy，不额外缩放或下移。",
            "经典版小地图标记顶边上提 marker_top_offset_px；minimap_px 保持地面坐标，"
            "minimap_marker_px 才是标记顶边坐标。",
        ],
        "files": sorted(files.keys()),
        "coord": {
            "world": "WZ / 客户端世界坐标（y 向下）；world / *_world 字段都是它",
            "world_to_fullmap": f"fullmap_px = (world - ({minx}, {miny})) * {s}",
            "fullmap_to_world": f"world = fullmap_px / {s} + ({minx}, {miny})",
            "world_to_minimap": (f"minimap_px = ((world + ({mcx}, {mcy})) / {msc})"
                                 f" * ({msx}, {msy}) - ({mbx}, {mby})"
                                 if has_mm else "本图没有小地图 canvas"),
            "minimap_marker_px": "预览 HUD / 导出 PNG 上标记顶边的落点；"
                                  "经典版 = minimap_px + marker_top_offset_px",
        },
        "fullmap": {**im_size, "minx": minx, "miny": miny, "s": s,
                    "file": "fullmap.png" if full_png else None},
        "down_jump": down_jump,
        "spawn_summary": spawn_analysis["summary"],
        "minimap": ({"file": "minimap.png",
                     "mask_file": ("minimap_mask.png"
                                   if mm_mask_file is not None else None),
                     **(mm_size or {}),
                     "src": mm.get("src"), "center_x": mcx, "center_y": mcy,
                     "mag": mm.get("mag"), "scale": msc, "sx": msx, "sy": msy,
                     "marker_top_offset_px": mm.get("marker_top_offset_px", 0),
                     "view_h": mm.get("view_h"), "scroll_max": mm.get("scroll_max")}
                    if has_mm else None),
        "counts": counts,
        "footholds": FH, "ladders_ropes": LR, "portals": PT,
        "life_points": LIFE, "npcs": NPCS,
    }
    jpath = outdir / "annotations.json"
    jpath.write_text(json.dumps(ann, ensure_ascii=False, indent=2), encoding="utf-8")

    def url_of(name):
        if name not in files:
            return ""
        try:
            return _res_url(outdir / name)
        except ValueError:              # --out 指到 .exports 之外，前端没法静态取
            return ""

    return {"map": mid, "name": d.get("name", ""), "dir": str(outdir),
            "source": source,
            "url": url_of("fullmap.png"),
            "minimap_url": url_of("minimap.png"),
            "mask_url": url_of("minimap_mask.png"),
            "json_url": url_of("annotations.json"),
            "fullmap": im_size, "files": sorted(files.keys()), "counts": counts}


_pdjob: dict = {"running": False, "error": "", "done": 0, "total": 0,
                "stage": "", "failed": 0, "last_error": "", "source": ""}
_pdlock = threading.Lock()


def _pathdata_map_ids(cls: bool) -> list[str]:
    """两套地图库的列表结构本来就不同，这里显式分开取，避免一边改坏另一边。"""
    if cls:
        return [str(m["id"]) for m in c_cls_maps()["maps"]]
    return [str(m) for m in c_maps()["maps"]]


def _pathdata_run_all(cls: bool) -> None:
    """后台把当前数据源所有地图的寻路数据包逐张导出到对应分库。"""
    try:
        maps = _pathdata_map_ids(cls)
        _pdjob.update(total=len(maps),
                      stage=("导出全部寻路数据（怀旧服）" if cls
                             else "导出全部寻路数据（现代库）"))
        for mid in maps:
            try:
                c_map_pathdata(mid, cls=cls)
            except Exception as exc:            # noqa: BLE001
                _pdjob["failed"] += 1
                _pdjob["last_error"] = f"{mid}: {exc}"
            _pdjob["done"] += 1
            _pdjob["stage"] = f"导出全部寻路数据 {len(maps) - _pdjob['done']} 张剩余"
        _pdjob["stage"] = ""
    except Exception as exc:                    # noqa: BLE001
        _pdjob["error"] = str(exc)
    finally:
        _pdjob["running"] = False


def c_pathdata_export_all(body: dict) -> dict:
    cls = bool(body.get("cls"))
    with _pdlock:
        if _pdjob["running"]:
            raise CliError("上一轮全量寻路数据还在导出中", 1)
    # 先同步把任务置为运行中，前端启动后立刻轮询才不会把“还没拿到总数”
    # 误判成“导出完成 0 张”。
    _pdjob.update(running=True, error="", done=0, total=0,
                  stage="准备地图列表…", failed=0, last_error="",
                  source="cls" if cls else "mod")
    threading.Thread(target=_pathdata_run_all, args=(cls,), daemon=True).start()
    return {"started": True}


def c_pathdata_status() -> dict:
    return {**_pdjob}


def cmd_map_pathdata(a) -> int:
    d = c_map_pathdata(a.id, cls=bool(getattr(a, "cls", False)),
                       out=getattr(a, "out", "") or "")
    if a.json:
        _out(d, True)
    else:
        c = d["counts"]
        nm = f"（{d['name']}）" if d["name"] else ""
        print(f"寻路数据 {d['map']}{nm}: 整图 {d['fullmap']['w']}×{d['fullmap']['h']}"
              f" · 地面 {c['footholds']} 段 · 梯子 {c['ladders']} · 绳子 {c['ropes']}"
              f" · 传送门 {c['portals']} · 刷怪点 {c['life_points']} · NPC {c['npcs']}")
        print(f"目录: {d['dir']}")
        print("文件: " + " · ".join(d["files"]))
    return 0


def c_map_info(mid: str, _visited: set | None = None) -> dict:
    """查地图元信息，**不渲染**：世界坐标包围盒 / 预览缩放 / 刷怪统计。

    先知道「地图多大」，再决定导哪个窗口——比 map-export 快一个量级
    （只跑 nxmap 解析 map.json，不合成贴图不出图）。解析结果进
    .cache/map/<id>/（与预览共用缓存，之后 map-export 直接复用）。
    链接图自动转向目标图，返回带 link 字段。
    """
    ws = _need_ws()
    mid = str(mid).strip()
    if not re.fullmatch(r"\d{9}", mid):
        raise CliError("地图 id 应该是 9 位数字", 2)
    visited = _visited if _visited is not None else set()
    if mid in visited:
        raise CliError(f"link 成环了：{' → '.join(sorted(visited))} → {mid}", 1)
    visited.add(mid)
    outdir = CACHE / "map" / mid
    if not _map_cache_fresh(outdir):
        # 同 map-export：覆盖式刷新，不做整目录删除
        outdir.parent.mkdir(parents=True, exist_ok=True)
        _run(["nxmap", mid, str(outdir)], _nx_dir(), timeout=600)
    if not (outdir / "map.json").exists():
        raise CliError(f"nxmap 没产出 map.json（这个 id 存在吗？{mid}）", 1)
    _map_cache_stamp(outdir)
    mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
    link = str(mj.get("info", {}).get("link") or "").strip()
    if link and link != mid and re.fullmatch(r"\d{9}", link):
        d = c_map_info(link, visited)
        d["link"] = {"from": mid, "to": link}
        return d
    R = _render_mod()
    cx, cy, cw, chh = R.map_bounds(mj)          # 内容包围盒（不含 pad）
    minx, miny = cx - 40, cy - 40
    bw, bh = cw + 80, chh + 80                   # 渲染画布窗口（pad=40，与导出一致）
    s = 1.0                  # 渲染改成 1:1（真实尺寸），不再缩到 1600 宽
    life = [l for l in mj.get("life", []) if l.get("type") == "m"]
    mobnx = _nx_dir() / "Mob.nx"
    meta = {m["id"]: m for m in mob_meta(mobnx)} if mobnx.exists() else {}
    kinds = sorted({str(l.get("id", "")).lstrip("0") for l in life})
    _st = _mob_stat_table()

    def _kind_lv(k: str) -> int:
        lv = meta.get(k, {}).get("level") or 0
        if lv <= 0 and k in _st:
            lv = _st[k][0]
        return lv

    return {"id": mid,
            "bounds": {"x": cx, "y": cy, "w": cw, "h": chh},
            "world": {"x": minx, "y": miny, "w": bw, "h": bh},
            "scale": s,
            "preview_px": {"w": round(bw * s), "h": round(bh * s)},
            "life_count": len(life),
            "life_kinds": [{"id": k,
                            "name": meta.get(k, {}).get("name") or mob_names().get(k) or "",
                            "lv": _kind_lv(k),
                            "tier": meta.get(k, {}).get("tier", "normal")} for k in kinds],
            "mob_lv": ([min(lvs), max(lvs)]
                       if (lvs := [v for v in map(_kind_lv, kinds) if v > 0]) else None),
            "footholds": len(mj.get("foothold", [])),
            "ladders": len(mj.get("ladderRope", [])),
            # 地面段 [x1,y1,x2,y2]：可站立区域（含斜坡），导航/跳跃规划用
            "foothold_segs": [[f["x1"], f["y1"], f["x2"], f["y2"]]
                              for f in mj.get("foothold", [])],
            # 绳梯段 [x,y1,y2,l]：l=1 梯子 / 0 绳子
            "ladder_rope": [[lr["x"], lr["y1"], lr["y2"], lr.get("l", 0)]
                            for lr in mj.get("ladderRope", [])]}


def c_clear_cache() -> dict:
    if (_job["running"] or _clsjob["running"] or _wzjsjob["running"]
            or _assetsjob["running"] or _assetxjob["running"]
            or _iconsjob["running"] or _framejob["running"]):
        raise CliError("转换/建库正在进行中，等它完成再清除", 1)
    # 彻底清理：先把各子目录秒级改名挪进 trash，再**同步**把 trash 删干净——
    # 不能只挪不删，否则几十 GB 残在 trash 里占着盘（之前就是这么残留的）。
    for d in list(CACHE.iterdir()) if CACHE.exists() else []:
        if d.name == "trash":
            continue
        drop_dir(d) if d.is_dir() else (d.unlink() if d.is_file() else None)
    _sweep_trash_now()              # 真正删数据（几十 GB 要几分钟），删完才返回
    CACHE.mkdir(exist_ok=True)
    _lists.clear()
    _cls_asset_memo.update(key=None, catalog=None)
    # 顺手清掉记住的工作区：数据都清了，下次启动不该还默认进旧目录
    global _ws
    _ws = None
    _save_ws()
    return {"ok": True}


# ---------------------------------------------------------------- YOLO 训练集
# 合成「客户端画面帧 + YOLO 标注」：地形/怪物/掉落/玩家全部由数据生成，标注
# 直接来自合成时的世界坐标（零人工标注）。相机位置不是自由变量 —— 按客户端
# 相机模型采样（foothold 站位 → Camera.cpp 的 target=玩家−视口/2 → VR 钳制），
# 所以构图（含贴边、半空、玩家偏心）和真实游戏一致。

YOLO_CLASSES = ["mob", "boss", "drop", "player", "pet"]
_yjob: dict = {"running": False, "error": "", "stage": "", "done": 0, "total": 0,
               "log": [], "out": "", "url": "", "images": 0, "maps": 0, "total_maps": 0,
               "keepawake": "off", "inflight": {}, "kind": "train", "size": "",
               # 一键导出（2026-11-19）：phase 标记整体任务走到哪一阶段，避免两轮
               # 之间 _yolo_run 把 running 置 False 时前端停掉轮询；out_train /
               # out_val / n_train_img 让最终状态能同时交代两个包的成果。
               "phase": "", "out_train": "", "out_val": "", "n_train_img": 0,
               "boxes": {k: 0 for k in YOLO_CLASSES}, "failed": []}
_ylock = threading.Lock()
_ystop = threading.Event()
_ANN_LOCK = threading.Lock()   # annotations.jsonl 单写句柄，并行导出时追加要排队
# 边导出边打包（2026-11-18）：每张图落盘后立刻追加进 ZIP（ZIP_STORED，JPEG 已经
# 压过）。追加模式每次都重写中央目录，所以中途停止/崩溃时已入包的文件依然可解压。
_ZIP_LOCK = threading.Lock()
_YZIP_SEEN: dict = {}          # zip 路径 → 已入包条目集合（防重复追加）


def _yolo_zip_add(zpath: Path, paths: list, base: Path) -> int:
    """把 paths 里还没入包的文件追加进 zpath（arcname 按 base 相对路径），返回新增数。"""
    if not paths:
        return 0
    key = str(zpath)
    with _ZIP_LOCK:
        seen = _YZIP_SEEN.setdefault(key, set())
        new = []
        for p in paths:
            try:
                arc = Path(p).relative_to(base).as_posix()
            except Exception:                      # noqa: BLE001
                continue
            if arc not in seen:
                new.append((Path(p), arc))
        if not new:
            return 0
        zpath.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath, "a", zipfile.ZIP_STORED, allowZip64=True) as z:
            for p, arc in new:
                try:
                    z.write(p, arc)
                    seen.add(arc)
                except Exception:                  # noqa: BLE001
                    pass
        return len(new)


# ---------- 导出期间阻止系统休眠（Windows SetThreadExecutionState） ----------
# 全量导出挂机几小时：Windows 空闲计时器一到就睡眠，所有渲染线程被冻结，回来一看
# 进度没动过。ES_CONTINUOUS | ES_SYSTEM_REQUIRED 会持续重置「系统空闲计时器」，
# 阻止自动睡眠/自动休眠（屏幕仍可按电源策略关闭，不额外耗电）。
# 坑：ES_CONTINUOUS 状态记在**调用线程**上，必须由同一线程清除；所以专门起一条
# 常驻线程持有它，导出结束用 Event 唤醒它自己复位。线程随进程退出也会自动释放。
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_pwr_stop = threading.Event()
_pwr_thread: threading.Thread | None = None
_pwr_lock = threading.Lock()
_pwr_state = {"active": False, "error": ""}


def _pwr_set(flags: int) -> bool:
    try:
        import ctypes
        fn = ctypes.windll.kernel32.SetThreadExecutionState
        fn.argtypes = [ctypes.c_uint]
        fn.restype = ctypes.c_uint
        return bool(fn(ctypes.c_uint(flags).value))
    except Exception as e:                         # noqa: BLE001
        _pwr_state["error"] = f"防休眠不可用：{e}"
        return False


def _pwr_worker() -> None:
    """持有防休眠状态的专用线程：设置与复位都在本线程，退出即自动释放。"""
    _pwr_state["error"] = ""
    if not _pwr_set(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
        if not _pwr_state["error"]:
            _pwr_state["error"] = "系统拒绝设置防休眠状态（API 返回 0）"
    _pwr_stop.wait()                               # 整个导出期间挂在这里
    _pwr_set(_ES_CONTINUOUS)                       # 恢复系统默认空闲/休眠策略
    with _pwr_lock:
        _pwr_state["active"] = False


def _pwr_begin() -> dict:
    """导出开始：起专用线程持有防休眠状态，返回 {ok, error}。"""
    global _pwr_thread
    if sys.platform != "win32":
        return {"ok": False, "error": "非 Windows 平台"}
    old = _pwr_thread
    if old is not None and old.is_alive():          # 上一轮残留线程先让它复位退出
        _pwr_stop.set()
        old.join(timeout=1.0)
    with _pwr_lock:
        _pwr_stop.clear()
        _pwr_state.update(active=True, error="")
        t = threading.Thread(target=_pwr_worker, name="yolo-keepawake", daemon=True)
        t.start()
        _pwr_thread = t
    t.join(timeout=0.2)                            # 等 API 调用完，好读到失败原因
    return {"ok": not _pwr_state["error"], "error": _pwr_state["error"]}


def _pwr_end() -> None:
    """导出结束（完成/停止/异常）：复位电源策略。幂等，没开过也是空转。"""
    _pwr_stop.set()


def _yolo_log(msg: str) -> None:
    with _ylock:
        _yjob["log"] = (_yjob["log"] + [msg])[-200:]


def _yolo_tiers(cls: bool = False) -> dict:
    """mob id → tier（normal/boss/big）：普通怪和 BOSS 在训练集里分两类。"""
    if cls:
        try:
            return {str(m.get("id") or "").lstrip("0"): m.get("tier", "normal")
                    for m in c_cls_assets("mob", "").get("items") or []}
        except Exception:                      # noqa: BLE001
            return {}
    mobnx = _nx_dir() / "Mob.nx"
    if not mobnx.exists():
        return {}
    try:
        return {m["id"]: m.get("tier", "normal") for m in mob_meta(mobnx)}
    except Exception:                          # noqa: BLE001
        return {}


def _yolo_stand_points(mj: dict, step: int = 120, phase: float = 0.0) -> list:
    """玩家能站的位置：地面 foothold 段按 step 均匀采样 + 绳梯按 step 均匀采样。

    垂直段（|dx|<16）跳过 —— 那是崖壁不是地面，人物站不上去（用户 2026-11-16）。
    密度：每 120px 一个点（早期 8px 的 1/15，用户反馈「密度低十几倍」）。
    相机位置由站位反推（Camera.cpp: target = 玩家 − 视口/2），所以这份点集就是
    「相机可达集」的生成元 —— 不从 foothold 采样就会造出玩家站不到的构图。
    phase：每段采样起始偏移，换布局时抖一下点位，多布局不重复。
    """
    pts: list = []
    for f in mj.get("foothold", []):
        x1, y1 = float(f["x1"]), float(f["y1"])
        x2, y2 = float(f["x2"]), float(f["y2"])
        if abs(x2 - x1) < 16:
            continue                              # 垂直崖壁：人物站不了
        L = abs(x2 - x1)
        d = phase % step
        if d > L:
            d = L / 2.0
        while d <= L:
            t = d / L
            pts.append((x1 + (x2 - x1) * t, y1 + (y2 - y1) * t))
            d += step
    for lr in mj.get("ladderRope", []):
        x = float(lr["x"])
        y1, y2 = float(lr["y1"]), float(lr["y2"])
        lo, hi = (y1, y2) if y1 <= y2 else (y2, y1)
        d = (phase + x) % step                    # 每条绳相位随 x 错开
        if d > hi - lo:
            d = (hi - lo) / 2.0
        y = lo + d
        while y <= hi:
            pts.append((x, y))
            y += step
    return pts


def _visible_stands(pts: list, base_img, minx: float, miny: float) -> list:
    """用预览图 alpha 过滤「隐形平台」上的站位点。

    部分 foothold 是看不见的碰撞面（画面上是黑背景），点放上去红点/人物都会
    悬空 —— 硬性要求红点必须在看得见的地面上（用户 2026-11-16）。判据：
    脚底下 (x±2, y..y+5) 里至少 3 个不透明像素（薄平台也能过，黑区全透明被删）。
    """
    if base_img is None:
        return pts
    W, H = base_img.size
    alpha = base_img.getchannel("A").load()
    out = []
    for (wx, wy) in pts:
        x, y = int(round(wx - minx)), int(round(wy - miny))
        if not (0 <= x < W and 0 <= y < H):
            continue
        hit = 0
        for dy in range(6):
            for dx in (-2, 0, 2):
                px, py = x + dx, y + dy
                if 0 <= px < W and 0 <= py < H and alpha[px, py] > 40:
                    hit += 1
        if hit >= 3:
            out.append((wx, wy))
    return out


def _yolo_cam(px: float, py: float, vr: dict | None, W: int, H: int) -> tuple:
    """客户端相机：目标 = 玩家 − 视口/2，再钳进 VR（Camera.cpp:58-66）。"""
    vx, vy = px - W / 2, py - H / 2
    if vr:
        if vr["right"] - vr["left"] >= W:
            vx = min(max(vx, vr["left"]), vr["right"] - W)
        else:
            vx = (vr["left"] + vr["right"] - W) / 2
        if vr["bottom"] - vr["top"] >= H:
            vy = min(max(vy, vr["top"]), vr["bottom"] - H)
        else:
            vy = (vr["top"] + vr["bottom"] - H) / 2
    return vx, vy


def _yolo_views(mj: dict, vr, minx: float, miny: float, iw: int, ih: int,
                sizes: list, seed: str, base_img=None, anchors=()) -> list:
    """按地面尺寸自动均布相机窗口 [(left, top, W, H, px, py)]（预览图像素坐标）。

    窗口数量不用参数指定：站位点每 120px 一个、过掉隐形平台，剩下的每个点
    各出一个 1366×768 视窗（相机公式 + VR 钳制）—— 点必然踩在看得见的地面/
    绳子上，且沿地面均匀分布（用户 2026-11-16）。phase 由 seed 决定，多布局
    点位自然错开。后两位 (px, py) 是产生这个窗口的玩家站位（世界坐标）：
    相机被 VR 钳到贴边时窗口中心≠人物位置（客户端真实行为），前端红点标在
    人物脚底。
    """
    rng = random.Random(f"yolo:view:{seed}")
    pts = _visible_stands(_yolo_stand_points(mj, 120, rng.uniform(0, 120)),
                          base_img, minx, miny)
    if not pts:
        return []

    def _cl(v, lo, hi):
        return max(lo, min(v, hi)) if hi >= lo else lo

    views: list = []
    for (ax, ay) in list(anchors)[:4]:
        W, H = rng.choice(sizes)
        views.append((_cl(int(ax - W / 2), 0, iw - W),
                      _cl(int(ay - H / 2), 0, ih - H), W, H, ax, ay))
    for (px, py) in pts:
        W, H = rng.choice(sizes)
        vx, vy = _yolo_cam(px, py, vr, W, H)
        views.append((_cl(round(vx - minx), 0, iw - W),
                      _cl(round(vy - miny), 0, ih - H), W, H, px, py))
    return views


def _yolo_window(full, backs, tex, left: int, top: int, W: int, H: int,
                 minx: float, miny: float):
    """从整图合成结果里裁一个客户端窗口：先画背景视差层（屏幕空间），再贴前景。"""
    from PIL import Image
    R = _render_mod()
    canvas = Image.new("RGBA", (W, H), (16, 18, 24, 255))
    if backs:
        R.draw_backs_view(canvas, backs, tex,
                          (left + minx) + W / 2, (top + miny) + H / 2,
                          W, H, front=0)
    canvas.paste(full, (-left, -top), full)
    return canvas.convert("RGB")


def _yolo_label(boxes: list, left: int, top: int, W: int, H: int,
                min_vis: float = 0.25, mob_name: dict | None = None,
                iname: dict | None = None) -> tuple:
    """世界（合成图）坐标框 → YOLO 归一化框；可见面积 <25% 的不标（露太少学不了）。

    返回 (txt框列表, 命名框列表)：后者给 annotations.jsonl（2026-11-17：
    标注数据要带怪物名字和掉落物品名字），怪=怪名、掉落=物品名。
    2026-11-18 用户：随机玩家名是生成器编的、没有意义，玩家框只标类别
    （c=3）不写 name，避免把无意义的随机字符串混进标注。
    """
    out: list = []
    named: list = []
    for cls, p in boxes:
        x0, y0 = p["x"] - left, p["y"] - top
        x1, y1 = x0 + p["w"], y0 + p["h"]
        ix0, iy0 = max(0, x0), max(0, y0)
        ix1, iy1 = min(W, x1), min(H, y1)
        w, h = ix1 - ix0, iy1 - iy0
        if w < 3 or h < 3:
            continue
        if w * h < min_vis * max(1, p["w"] * p["h"]):
            continue
        cx, cy, bw, bh = ((ix0 + ix1) / 2 / W, (iy0 + iy1) / 2 / H,
                          w / W, h / H)
        out.append((cls, cx, cy, bw, bh))
        ent = {"c": cls, "x": round(cx, 6), "y": round(cy, 6),
               "w": round(bw, 6), "h": round(bh, 6)}
        if cls in (0, 1):                      # mob / boss
            kid = str(p.get("kind", ""))
            ent["id"] = kid
            ent["name"] = (mob_name or {}).get(kid, "")
        elif cls == 4:                         # pet：宠物框带 id/name，便于后续统计
            ent["id"] = str(p.get("id", ""))
            ent["name"] = p.get("name", "")
        elif cls == 2:                         # drop：正数=道具 id(zfill8 查名)、负数=金币
            iid = str(p.get("item", ""))
            ent["id"] = iid
            if iid.lstrip("-").isdigit() and int(iid) < 0:
                ent["name"] = "金币"
            else:
                ent["name"] = (iname or {}).get(iid.zfill(8), "")
        else:                                  # player：只标类别，不写随机名
            # 2026-11-18 用户：随机玩家名没有意义，标注里不需要出现；
            # cls=3 已经表明「这是玩家」，不再附 id/name 字段
            pass
        named.append(ent)
    return out, named


def _yolo_montage(samples: list, path: Path) -> None:
    """抽检拼图：画了框的缩略图网格，肉眼确认标签/锚点没偏。"""
    from PIL import Image, ImageDraw, ImageFont
    if not samples:
        return
    tw = 320
    tiles = []
    for (img, lbl, W, H) in samples[:16]:
        s = tw / W
        th = max(1, round(H * s))
        th_img = img.resize((tw, th), Image.LANCZOS)
        d = ImageDraw.Draw(th_img)
        colors = [(255, 96, 96), (255, 176, 32), (64, 208, 255), (120, 255, 140)]
        for (c, cx, cy, bw, bh) in lbl:
            x0 = (cx - bw / 2) * tw
            x1 = (cx + bw / 2) * tw
            y0 = (cy - bh / 2) * th
            y1 = (cy + bh / 2) * th
            d.rectangle((x0, y0, x1, y1), outline=colors[c % 4], width=2)
        tiles.append(th_img)
    cols = 4
    rows = (len(tiles) + cols - 1) // cols
    ch = max(t.height for t in tiles)
    out = Image.new("RGB", (cols * tw, rows * ch), (18, 20, 24))
    for i, t in enumerate(tiles):
        out.paste(t, ((i % cols) * tw, (i // cols) * ch))
    out.save(path, quality=90)


# ---- 「双击即训」训练包：train.bat + 便携 Python 下载器（随数据集一起导出） ----
# ps1 刻意纯 ASCII：PowerShell 5.1 对无 BOM 的 ps1 按 ANSI 读，非中文 locale
# 的机器上中文注释会变乱码，干脆全英文。
_Y_FETCH_PS1 = r"""# Download a portable CPython 3.12 (nuget.org official build) into .\ .pyruntime\
# Called by train.bat only. Same trick as WzToolkit's own build system.
param([string]$Version = "3.12.4")
$ErrorActionPreference = "Stop"
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}

$dst = Join-Path (Get-Location) ".pyruntime"
$exe = Join-Path $dst "python.exe"
if (Test-Path $exe) { Write-Host "[Python] .pyruntime already present, skip."; exit 0 }

if (-not (Test-Path ".dl")) { New-Item -ItemType Directory -Force -Path ".dl" | Out-Null }
$zip = Join-Path (Get-Location) ".dl\python.nupkg"
$url = "https://www.nuget.org/api/v2/package/python/$Version"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$curl = Join-Path $env:SystemRoot "System32\curl.exe"
$ok = $false
for ($i = 1; $i -le 3; $i++) {
    try {
        if (Test-Path $curl) {
            & $curl -fL --silent --show-error --retry 2 --connect-timeout 30 -o $zip $url
            if ($LASTEXITCODE -ne 0) { throw "curl exit code $LASTEXITCODE" }
        } else {
            $ProgressPreference = "SilentlyContinue"
            Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -TimeoutSec 600
        }
        $z = [System.IO.Compression.ZipFile]::OpenRead((Resolve-Path $zip))
        $z.Dispose()
        $ok = $true
        break
    } catch {
        Write-Host "[Python] download attempt $i failed: $($_.Exception.Message)"
        if (Test-Path $zip) { Remove-Item -Force $zip -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 2
    }
}
if (-not $ok) { Write-Host "[ERROR] download failed (nuget.org unreachable?)"; exit 1 }

$tmp = Join-Path (Get-Location) ".dl\extract"
if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
[System.IO.Compression.ZipFile]::ExtractToDirectory((Resolve-Path $zip), $tmp)
if (-not (Test-Path (Join-Path $tmp "tools\python.exe"))) {
    Write-Host "[ERROR] unexpected package layout"; exit 1
}
New-Item -ItemType Directory -Force -Path $dst | Out-Null
Copy-Item (Join-Path $tmp "tools\*") $dst -Recurse -Force
Remove-Item -Recurse -Force $tmp
Remove-Item -Force $zip -ErrorAction SilentlyContinue
& $exe -m ensurepip --default-pip | Out-Null
Write-Host "[Python] ready: $(& $exe -V)"
exit 0
"""

_Y_TRAIN_BAT = r"""@echo off
rem ============================================================
rem  WzToolkit YOLO 训练包 —— 双击即训
rem  自动：装 Python（没有就下载便携版）- 装 ultralytics/PyTorch - 开始训练
rem  IMGSZ 已按本次导出分辨率生成；轮数默认 100，可右键编辑本文件改 EPOCHS
rem ============================================================
setlocal
cd /d "%~dp0"

set "EPOCHS={{EPOCHS}}"
set "IMGSZ={{IMGSZ}}"

rem ---- [1/4] Python：优先包内便携版，其次系统 python，都没有就下载 ----
set "PYEXE="
if exist ".pyruntime\python.exe" set "PYEXE=.pyruntime\python.exe"
if not defined PYEXE where python >nul 2>nul && set "PYEXE=python"
if not defined PYEXE (
    echo [1/4] 本机没有 Python，自动下载便携版 3.12（约 15MB，装进 .pyruntime\，不碰系统）...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0_fetch-python.ps1"
    if exist ".pyruntime\python.exe" set "PYEXE=.pyruntime\python.exe"
)
if not defined PYEXE (
    echo.
    echo [错误] Python 没装上：检查网络（要访问 nuget.org）后关掉窗口重试；
    echo        或者自己装 Python 3.10+（安装时勾选 Add to PATH）再双击本文件。
    pause
    exit /b 1
)
echo [1/4] Python 就绪。

rem ---- [2/4] 依赖：ultralytics + PyTorch（装一次；有 NVIDIA 装 CUDA 版） ----
set "GPU=0"
where nvidia-smi >nul 2>nul && set "GPU=1"
"%PYEXE%" -c "import ultralytics, torch" >nul 2>nul
if not errorlevel 1 goto deps_ok
if "%GPU%"=="1" (
    echo [2/4] 检测到 NVIDIA 显卡：安装 CUDA 版 PyTorch + ultralytics（首次约 2.5GB，要等一会）...
    "%PYEXE%" -m pip install --quiet torch torchvision --index-url https://download.pytorch.org/whl/cu124
) else (
    echo [2/4] 未检测到 NVIDIA 显卡：安装 CPU 版（约 250MB）。CPU 训练很慢，仅建议用来跑通流程。
)
"%PYEXE%" -m pip install --quiet ultralytics
if errorlevel 1 (
    echo [错误] 依赖安装失败：检查网络（要访问 pypi.org / download.pytorch.org）后重试。
    pause
    exit /b 1
)
:deps_ok
echo [2/4] 依赖就绪。

rem ---- [3/4] dataset.yaml 的 path 改成当前目录（整个包挪到别的机器/路径也能跑） ----
"%PYEXE%" -c "import io,os,re;p=os.getcwd().replace(chr(92),'/');s=io.open('dataset.yaml',encoding='utf-8').read();io.open('dataset.yaml','w',encoding='utf-8',newline='\n').write(re.sub(r'(?m)^path:.*','path: '+p,s))"
echo [3/4] dataset.yaml 已指向当前目录。

rem ---- [4/4] 基座权重：包里有 .pt 就用包里的（不联网）；实在没有才让 ultralytics 下 ----
rem 自己已经下好的权重（比如 yolo11s.zip）：改名为 yolo11s.pt 放到本文件旁边即可。
rem 想在已训好的模型上接着练：把那个 best.pt 改名 continue.pt 放到本文件旁边。
set "BASE="
if exist "continue.pt" set "BASE=continue.pt"
if not defined BASE if exist "yolo11s.pt" set "BASE=yolo11s.pt"
if not defined BASE if exist "yolo11m.pt" set "BASE=yolo11m.pt"
if not defined BASE if exist "yolo11l.pt" set "BASE=yolo11l.pt"
if not defined BASE if exist "yolo11n.pt" set "BASE=yolo11n.pt"
if not defined BASE if exist "yolov8s.pt" set "BASE=yolov8s.pt"
if not defined BASE if exist "yolov8n.pt" set "BASE=yolov8n.pt"
if not defined BASE for %%f in (*.pt) do if not defined BASE set "BASE=%%f"
if not defined BASE set "BASE=yolo11s.pt"
echo [4/4] 基座权重：%BASE%

rem ---- [4/4] 训练（结果输出到 train\；重复运行存 train2\、train3\…，不覆盖） ----
rem 分辨率严格跟随导出设置（IMGSZ 见文件顶部）；CPU 训练很慢，内存不足时自己调小
set "BATCH=-1"
if not "%GPU%"=="1" set "BATCH=8"
echo [4/4] 开始训练：%EPOCHS% 轮，分辨率 %IMGSZ%，结果输出到 train\ ...
rem 注意1：ultralytics 新版没有 __main__，python -m 跑不了，必须走 YOLO API
rem 注意2：project='.' 会被 ultralytics 忽略退回 runs\detect\，必须传绝对路径
"%PYEXE%" -c "import os,sys; from ultralytics import YOLO; YOLO(sys.argv[1]).train(data='dataset.yaml', epochs=%EPOCHS%, imgsz=%IMGSZ%, batch=%BATCH%, project=os.getcwd(), name='train')" "%BASE%"

echo.
echo ============================================================
if errorlevel 1 (
    echo  训练异常退出：往上翻看报错信息。
    echo  若是下载基座权重的报错：把 yolo11s.pt 放到本文件旁边再双击一次（离线可用）。
) else (
    echo  训练完成！最优权重：train\weights\best.pt
    echo  曲线 / 混淆矩阵 / 验证图都在 train\ 目录里。
)
echo ============================================================
pause
"""

_Y_README_TXT = """WzToolkit YOLO 训练包（导出即得，双击即训）
================================================

包内文件：
  images\\train|val\\   训练/验证图（1366x768 客户端画面合成）
  labels\\train|val\\   同名 YOLO txt 标注（4 类：mob / boss / drop / player）
  annotations.jsonl    每张图一行：所有框 + 怪物名 / 物品名（玩家只标类别）
  dataset.yaml         ultralytics 数据集描述
  classes.txt          类别顺序（与 txt 第一列对应）
  _preview.jpg         抽检拼图（训练前先看它确认标注贴合）
  train.bat            双击 = 自动装环境 + 开始训练
  _fetch-python.ps1    train.bat 调用：没有 Python 时下载便携版（15MB）
  yolo11s.pt           （可选，自己放）基座权重，放进去就不用联网下载

用法：双击 train.bat。它会：
  1. 没有可用的 Python 就自动下载便携版到 .pyruntime\\（不污染系统）
  2. 安装 ultralytics + PyTorch（检测到 NVIDIA 显卡自动装 CUDA 版）
  3. 把 dataset.yaml 的 path 改成当前目录（包挪到别的机器也能跑）
  4. 开始训练，结果输出到 train\\ 目录

基座权重（放不放都能跑）：
  默认用 yolo11s。自己下到的是 yolo11s.zip 之类的文件——改名成 yolo11s.pt，
  丢在本文件旁边，train.bat 就会直接用它，不联网。
  想在自己已训好的模型上接着练：把那个 best.pt 改名 continue.pt 放这里。
  一个 .pt 都没有时才让 ultralytics 联网下载 yolo11s.pt（需要能访问 GitHub）。

结果：train\\weights\\best.pt（最优权重）、train\\results.png（loss/mAP 曲线）。
本轮默认包含两类抗干扰样本：按怪物等级匹配的 hit 命中特效（怪物框仍按本体
标注），以及怪物脚下 4~12 件密集掉落堆叠（掉落框与怪物框同时保留）。
重跑：直接再双击，新一轮结果存到 train2\\、train3\\……不会覆盖旧结果。
改参：右键 train.bat → 编辑，改 EPOCHS（轮数）。IMGSZ 已按导出分辨率预置，一般不用动。
整个包（含 .pyruntime）可以拷到任何 Windows 机器直接双击训练。

独立验证集（2026-11-19 起训练集与验证集分开导出）：
  验证集不在本包内，在 ..\\yolo-val\\<时间戳>\\（2712 张，独立布局 seed 重新
  随机摆位/相机相位，画面与训练集不重复，mAP 才可信）。
  本包为了「拷到任何机器都能双击」，dataset.yaml 的 val 暂指回 images/train，
  等于没有真实验证。要用真实验证集，训练前把 dataset.yaml 里这行：
      val: images/train
  改成验证集目录（绝对路径，或相对 path 的相对路径）：
      val: ../yolo-val/20261119-164206/images/val
  然后照常双击 train.bat 即可，best.pt 和 mAP 曲线才有意义。
  Kaggle 训练不用手动改：kernel 同时挂训练集与验证集两个 dataset，
  train_yolo.py 会自动合成 train/val 各指一份的 dataset.yaml。
"""


def _yolo_train_imgsz(sizes) -> str:
    """把导出窗口尺寸换算成 ultralytics 的 imgsz 表达式（写进 train.bat）。

    方形（736x736）→ 单整数 736，训练零缩放；长方形（1366x768）→ [h, w]
    列表，两边取 32 的整数倍（YOLO stride 要求，1366x768 → [768,1344]）。
    多种尺寸混导时取各边最大值，保证不丢细节。写死 1280 会让 736 导出被
    二次缩放，这是 2026-11-19 用户报的「训练脚本和导出配置对不上」。"""
    wh = [(int(w), int(h)) for (w, h) in (sizes or []) if int(w) > 0 and int(h) > 0]
    if not wh:
        return "768"
    w = max(x for x, _ in wh)
    h = max(y for _, y in wh)

    def _m32(v: int) -> int:
        return max(32, (v // 32) * 32)

    if w == h:
        return str(_m32(w))
    return f"[{_m32(h)},{_m32(w)}]"


def _yolo_trainpack(run: Path, imgsz: str = "768", epochs: int = 100) -> None:
    """把数据集目录补齐成自包含训练包：classes.txt / dataset.yaml（val 空时指回
    train，ultralytics 不接受空验证集）/ train.bat（GBK+CRLF）/ 便携 Python 下载器
    / 训练说明。train.bat 里的 IMGSZ/EPOCHS 取自本次导出配置，不再写死。
    双击 train.bat = 自动装环境 + 训练，用户 2026-11-17。"""
    d_va = run / "images" / "val"
    has_val = False
    try:
        has_val = next(d_va.iterdir(), None) is not None
    except OSError:
        pass
    (run / "classes.txt").write_text("\n".join(YOLO_CLASSES) + "\n", encoding="utf-8")
    val_line = "images/val" if has_val else "images/train"
    note = "" if has_val else (
        "# 独立验证集另见 .exports/yolo-val/<时间戳>/（本包自包含，val 暂指回 train）\n"
        "# 要真实 mAP 请把下一行 val 指到该目录的 images/val，见 训练说明.txt\n")
    (run / "dataset.yaml").write_text(
        f"path: {run.as_posix()}\ntrain: images/train\n{note}val: {val_line}\n"
        f"nc: {len(YOLO_CLASSES)}\nnames: {json.dumps(YOLO_CLASSES)}\n",
        encoding="utf-8")
    (run / "_fetch-python.ps1").write_text(_Y_FETCH_PS1, encoding="ascii",
                                           newline="\r\n")
    (run / "train.bat").write_bytes(
        _Y_TRAIN_BAT.replace("{{IMGSZ}}", imgsz)
        .replace("{{EPOCHS}}", str(epochs))
        .replace("\n", "\r\n").encode("gbk"))
    (run / "训练说明.txt").write_text(_Y_README_TXT, encoding="utf-8-sig",
                                      newline="\r\n")


_Y_VAL_README_TXT = """WzToolkit YOLO 验证集（独立 seed 合成，导出即得）
================================================

这是一套**独立**验证集：用与训练集完全不同的布局 seed 重新随机了怪物摆位、
掉落、玩家外观和相机窗口相位，画面与训练集不重复。因此它的 mAP 才是可信的
泛化指标，而不是把同分布图切一部分出来那种虚高数字。

包内文件：
  images\\val\\        验证图（分辨率与训练集导出设置一致）
  labels\\val\\        同名 YOLO txt 标注（4 类：mob / boss / drop / player）
  annotations.jsonl   每张图一行：所有框 + 怪物名 / 物品名
  dataset.yaml        train / val 都指向 images/val（ultralytics 必须有 train 字段）
  classes.txt         类别顺序（与 txt 第一列对应）
  _preview.jpg        抽检拼图

用法（训完后拿 best.pt 评估）：
  yolo val model=train\\weights\\best.pt data=dataset.yaml imgsz=736
  或 Python：
    from ultralytics import YOLO
    YOLO("best.pt").val(data="dataset.yaml", imgsz=736)

imgsz 必须和训练时一致（看训练集包的 train.bat 顶部 IMGSZ），否则指标不可比。
Kaggle 上本目录已作为独立数据集 pancakesman/wztool-yolo-736-val-v1 上传，
训练 kernel 的 dataset_sources 同时挂它和训练集 pancakesman/wztool-yolo-736-v2；
train_yolo.py 会自动合成 train/val 各指一份的 dataset.yaml，不用手动改。
"""


def _yolo_valpack(run: Path, imgsz: str) -> None:
    """验证集包：不像训练包那样带 train.bat（不训练），只给 dataset.yaml +
    classes.txt + 说明。train 字段指回 val，避免 ultralytics 因空 train 报错。"""
    (run / "classes.txt").write_text("\n".join(YOLO_CLASSES) + "\n", encoding="utf-8")
    (run / "dataset.yaml").write_text(
        f"path: {run.as_posix()}\ntrain: images/val\nval: images/val\n"
        f"nc: {len(YOLO_CLASSES)}\nnames: {json.dumps(YOLO_CLASSES)}\n",
        encoding="utf-8")
    txt = _Y_VAL_README_TXT.replace("imgsz=736", f"imgsz={imgsz}")
    (run / "验证集说明.txt").write_text(txt, encoding="utf-8-sig",
                                       newline="\r\n")


def _yolo_windows_query(mid: str, size: str = "", cls: bool = False) -> dict:
    """手动精调模式：给一张图按地面自动均布「建议相机窗口」+ VR 合法范围
    （都是预览图像素坐标）。

    前端拿这份做初始框，用户拖/微调后把最终窗口列表传回 /api/yolo/export
    （windows 参数），导出时不再自动采样。
    """
    mid = str(mid).strip()
    if not re.fullmatch(r"\d{1,9}", mid):
        raise CliError("地图 id 应该是数字", 2)
    d = c_map_export(mid, preview=True, cls=bool(cls), no_bg=True)
    outdir = Path(d["dir"])
    mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
    if not mj.get("foothold"):
        raise CliError("这张图没有 foothold，采不出相机窗口", 1)
    ov = d.get("overlay") or {}
    minx, miny = float(ov["minx"]), float(ov["miny"])
    iw, ih = int(ov["w"]), int(ov["h"])
    vr = d.get("vr") or _map_vr(outdir, mj)
    try:
        W, H = (int(x) for x in str(size or "1366x768").lower().split("x"))
    except Exception:                          # noqa: BLE001
        W, H = VIEW_W, VIEW_H
    from PIL import Image
    base = Image.open(outdir / "preview_nobg.png")
    views = _yolo_views(mj, vr, minx, miny, iw, ih, [(W, H)], f"{mid}:edit",
                        base, ())
    pps = [[round(v[4] - minx), round(v[5] - miny)] if len(v) >= 6 else None
           for v in views]
    vrpx = None
    if vr:
        vrpx = [round(vr["left"] - minx), round(vr["top"] - miny),
                round(vr["right"] - minx), round(vr["bottom"] - miny)]
    return {"id": mid, "minx": minx, "miny": miny, "iw": iw, "ih": ih, "vr": vrpx,
            "views": [[int(l), int(t), W, H] for (l, t, _w, _h, *_r) in views],
            "pps": pps}


# 精调页「实时画面」整图合成缓存（单槽：只留当前地图当前 seed 的合成结果）
_yview_cache: dict = {}


def _yolo_composite(mid: str, cls: bool, seed: str, skill_hits: bool = False,
                    pile_drops: bool = False):
    """整图合成（底图 + 怪物 + 掉落 + 0~5 随机玩家，布局由 seed 决定）→ PIL Image。

    精调页右侧「实时画面」用：一次渲染整张合成图，前端本地裁剪窗口 —— 拖窗口时
    裁剪是纯客户端操作，不用每次拖动都请求服务端重渲染。seed 变了（🎲 换一批）
    才重新合成。
    """
    from PIL import Image
    key = (str(mid), bool(cls), str(seed), bool(skill_hits), bool(pile_drops))
    ent = _yview_cache.get("cur")
    if ent and ent[0] == key:
        return ent[1]
    d = c_map_export(str(mid), preview=True, cls=bool(cls), no_bg=True)
    outdir = Path(d["dir"])
    mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
    ov = d.get("overlay") or {}
    base = Image.open(outdir / "preview_nobg.png").convert("RGBA")
    backs = mj.get("back") or []
    R = _render_mod()
    tex = R.TexStore([str(outdir / "img")])
    im = base.copy()
    lay = f"{mid}:view:{seed}"
    hit_pool = _skill_hit_pool_load(cls=bool(cls)) if skill_hits else []
    got, places = _composite_mobs(_need_ws(), None, mj, im, lay, 1, cls=bool(cls),
                                  skill_hits=bool(hit_pool), hit_pool=hit_pool)
    im = got if got is not None else im
    got, _ = _composite_drops(None, mj, im, lay, mob_places=places,
                              pile_drops=bool(pile_drops))
    im = got if got is not None else im
    got, _ = _composite_players(None, mj, im, lay, pets=True,
                                player_range=(0, 10))
    im = got if got is not None else im
    val = (im, backs, tex, float(ov["minx"]), float(ov["miny"]),
           list(places or []))
    _yview_cache.clear()
    _yview_cache["cur"] = (key, val)
    return val


def _yolo_composite_info(mid: str, cls: bool, seed: str, skill_hits: bool,
                         left: int | None = None, top: int | None = None,
                         width: int | None = None, height: int | None = None) -> dict:
    """当前预览窗口实际叠加的命中技能（按职业 + 技能聚合）。"""
    val = _yolo_composite(str(mid), bool(cls), str(seed), bool(skill_hits))
    places = val[5] if len(val) > 5 else []
    clipped = None if None in (left, top, width, height) else (
        int(left), int(top), int(width), int(height))
    counts: dict[tuple[str, str], dict] = {}
    for p in places:
        if not p.get("hit") or not p.get("skill"):
            continue
        if clipped:
            l, t, w, h = clipped
            px, py = int(p.get("x") or 0), int(p.get("y") or 0)
            pw, ph = int(p.get("w") or 0), int(p.get("h") or 0)
            if px >= l + w or px + pw <= l or py >= t + h or py + ph <= t:
                continue
        job = str(p.get("skill_job") or "")
        sid = str(p.get("skill") or "")
        key = (job, sid)
        row = counts.setdefault(key, {
            "job": job, "id": sid,
            "name": str(p.get("skill_name") or sid),
            "count": 0,
        })
        row["count"] += 1
    hits = sorted(counts.values(), key=lambda r: (-int(r.get("count") or 0),
                                                   str(r.get("job") or ""),
                                                   str(r.get("id") or "")))
    return {"id": str(mid), "count": sum(int(r["count"]) for r in hits),
            "skills": len(hits), "hits": hits}


def _yolo_pet_preview(mid: str, seed: str, out: Path,
                      W: int = 1366, H: int = 768) -> dict:
    """Compose one real client window around a player, for pet QA."""
    d = c_map_export(str(mid), preview=True, cls=False, no_bg=True)
    outdir = Path(d["dir"])
    mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
    ov = d.get("overlay") or {}
    minx, miny = float(ov["minx"]), float(ov["miny"])
    from PIL import Image
    base = Image.open(outdir / "preview_nobg.png").convert("RGBA")
    backs = mj.get("back") or []
    R = _render_mod()
    tex = R.TexStore([str(outdir / "img")])
    im = base.copy()
    lay = f"{mid}:petpreview:{seed}"
    got, _ = _composite_mobs(_need_ws(), None, mj, im, lay, 1)
    im = got if got is not None else im
    got, _ = _composite_drops(None, mj, im, lay)
    im = got if got is not None else im
    got, places = _composite_players(None, mj, im, lay,
                                     pool=_player_pool_load(), pets=True,
                                     pet_pool=_yolo_pet_pool_load(),
                                     player_range=(0, 10))
    im = got if got is not None else im
    if places:
        p = places[0]
        cx = minx + p["x"] + p["w"] / 2
        cy = miny + p["y"] + p["h"] / 2
        left = max(0, min(round(cx - W / 2), im.width - W))
        top = max(0, min(round(cy - H / 2), im.height - H))
    else:
        left = max(0, (im.width - W) // 2)
        top = max(0, (im.height - H) // 2)
    win = _yolo_window(im, backs, tex, left, top, W, H, minx, miny)
    out.parent.mkdir(parents=True, exist_ok=True)
    win.save(out)
    return {"out": str(out), "players": len(places),
            "pets": len(_yolo_pet_pool_load()), "left": left, "top": top}


def _yolo_run(maps: list, mode: str, layouts: int, sizes: list,
              val_pct: int, flags: dict, out_root: Path,
              windows: dict | None = None, cover: bool = False,
              max_views: int = 0, li_off: int = 0, workers: int = 4,
              auto_zip: bool = False, keepawake: bool = True,
              val_only: bool = False) -> None:
    # val_only（2026-11-19）：验证集专用——所有窗口写进 images/val，输出到独立
    # 的 yolo-val 根目录。调用方传大 li_off 让 seed 与训练集错开，这样验证画面
    # 是「重新随机摆位/重新采样相机」的独立样本，而不是同分布切分（后者 mAP
    # 虚高，正是 2026-11-17 取消验证集的理由）。
    # li_off：布局序号偏移（补导第 N 套布局时用，seed 也随之错开不重复）
    # workers：并发线程数（2026-11-17 加）。**地图级并行**：每张图一条线程独立
    # 走「导出 → 逐布局/逐窗口合成（怪/掉落/玩家随机坐标）→ 落盘 + 标注」。
    # 正确性约定：所有随机都来自 random.Random(seed)（seed = 地图id:布局:窗口），
    # 不碰全局 random —— 并行结果与单线程逐位一致；线程间共享的只有只读表
    # （tiers/mobname/iname）、带锁缓存（帧解码 LRU / 角色渲染 memo / mob_meta
    # 单飞）和进度（_ylock）+ 标注文件（_ANN_LOCK）。合成/JPEG 编码等 PIL 热区
    # 会释放 GIL，多线程真提速；每线程同时持一张大底图，worker 越多越吃内存。
    from PIL import Image
    from concurrent.futures import ThreadPoolExecutor, as_completed
    runs = out_root
    run = runs / time.strftime("%Y%m%d-%H%M%S")
    zpath = run.with_suffix(".zip") if auto_zip else None   # 边导边打包的目标包
    d_tr, d_va = run / "images" / "train", run / "images" / "val"
    l_tr, l_va = run / "labels" / "train", run / "labels" / "val"
    workers = max(1, min(16, int(workers)))
    # 玩家外观池：建库阶段预渲染好，导出每窗口只读现成 PNG（否则每窗口 888ms
    # 都在跑 nxchar）。只加载一次显式传入，避免每个窗口都去 stat/读 manifest。
    ppool = _player_pool_load()
    if ppool:
        _yolo_log(f"玩家外观池已启用（{len(ppool)} 套，导出跳过逐窗口渲染）")
    else:
        _yolo_log("⚠ 玩家外观池未就绪：导出会退回「每窗口现渲一套」，速度慢几十倍；"
                  "建议点数据源面板「⬇ 转换缺失数据」补建")
    ppet = _yolo_pet_pool_load() if flags["player"] else []
    if flags["player"]:
        msg = f"pets: {len(ppet)} pool ready (1-3 per player, 0-10 players)" if ppet \
            else "pets: pool unavailable, players will not have pets"
        _yolo_log(msg)
    hit_pool = _skill_hit_pool_load(cls=(mode == "cls")) if flags.get("skill_hit") else []
    if flags.get("skill_hit"):
        if hit_pool:
            hit_sources = Counter(str(p.get("level_source") or "skill_order") for p in hit_pool)
            hit_skills = len({(p.get("job"), p.get("skill")) for p in hit_pool})
            known = (hit_sources["req_level"] + hit_sources["max_level"]
                     + hit_sources["job_range"])
            _yolo_log(
                f"skill-hit pool enabled: {hit_skills} skills / {len(hit_pool)} frames; "
                "sample by skill, lower-level first"
            )
            if known:
                _yolo_log(f"skill-hit level metadata: {known} frames use req/max/job level")
            if hit_sources["skill_order"]:
                _yolo_log(
                    f"skill-hit level fallback: {hit_sources['skill_order']} frames use "
                    "job/skill-id order (client visual data has no level)"
                )
        else:
            _yolo_log("skill-hit pool empty: no target-layer effect frames are available")
    pile_drops = bool(flags.get("drop_pile", False))
    if pile_drops:
        _yolo_log("dense foot-drop piles enabled: stacked drops around monster feet")

    ann = None
    try:
        # 防休眠必须放在 try 内：这样连「准备阶段就抛异常」也会被 finally 复位，
        # 绝不会把「系统永不睡眠」的状态残留在服务进程里
        pwr = _pwr_begin() if keepawake else {"ok": False, "error": ""}
        with _ylock:
            _yjob["keepawake"] = "on" if pwr["ok"] else "off"
        if keepawake:
            if pwr["ok"]:
                _yolo_log("导出期间已阻止系统自动睡眠/休眠，结束时自动恢复")
            else:
                _yolo_log(f"⚠ 防休眠未生效：{pwr['error']}（导出不受影响，别让系统自己睡了）")
        ws = _need_ws()
        R = _render_mod()
        classic_mode = (mode == "cls")
        tiers = _yolo_tiers(classic_mode)
        # 标注名字表（用户 2026-11-17：标注要带怪物名/掉落物名）：
        # 怪 id → 名（Mob.nx 缓存，秒读）；物品 id(zfill8) → 名（vendor/itemnames.json）
        mobname: dict = {}
        if classic_mode:
            try:
                mobname = {str(m.get("id") or "").lstrip("0"): (m.get("name") or "")
                           for m in c_cls_assets("mob", "").get("items") or []}
            except Exception:                  # noqa: BLE001
                mobname = {}
        else:
            mobnx = _nx_dir() / "Mob.nx"
        if not classic_mode and mobnx.exists():
            try:
                mobname = {m["id"]: (m.get("name") or "") for m in mob_meta(mobnx)}
            except Exception:                      # noqa: BLE001
                mobname = {}
        # 物品名（zfill8 → 名）：怀旧服中文表优先（json_a2909 TextAsset），
        # 没有的退服务端英文表（vendor/itemnames.json）
        iname: dict = {}
        try:
            for iid, cn in _cls_itemnames().items():
                iname[str(iid).zfill(8)] = cn
        except Exception:                          # noqa: BLE001
            pass
        try:
            for k, v in _itemnames().items():
                iname.setdefault(str(k), (v or {}).get("name") or "")
        except Exception:                          # noqa: BLE001
            pass
        ann_path = run / "annotations.jsonl"
        ann_path.parent.mkdir(parents=True, exist_ok=True)
        ann = ann_path.open("w", encoding="utf-8")
        for p in (d_tr, d_va, l_tr, l_va):
            p.mkdir(parents=True, exist_ok=True)
        with _ylock:
            # 窗口数逐图逐布局才知道（地面长度决定），边跑边累计；total_maps 固定
            # = 本轮地图总数，进度条按「整张图」走（窗口级 total 会一直 99% 虚高）
            _yjob.update(running=True, error="", stage=f"并发×{workers} 渲染中",
                         done=0, total=0, images=0, maps=0, total_maps=len(maps),
                         boxes={k: 0 for k in YOLO_CLASSES}, failed=[],
                         size=f"{sizes[0][0]}x{sizes[0][1]}",
                         out=str(run), url="", zip="", zipped=0, inflight={})
        samples_all: list = []

        def bump(mi: dict) -> None:
            """窗口 +1，并把该图完成比例钉成历史最大值。

            mi["total"] 是逐布局累加的：跑完布局 1 时 done/total=1.0，进入
            布局 2 时 total 翻倍会让它掉回 0.5 → 百分比整条回跳。用 max 记
            住历史峰值，total 再涨也不许倒退（图完成时由 maps+1 补齐剩余）。
            """
            with _ylock:
                _yjob["done"] = _yjob.get("done", 0) + 1
                mi["done"] += 1
                t = mi["total"] or 0
                if t:
                    mi["frac"] = max(mi.get("frac", 0.0),
                                     min(1.0, mi["done"] / t))

        def one_map(mid: str, ki: int) -> tuple[int, dict, list]:
            """单张地图全流程（线程池任务）：返回 (本图张数, 本图框数, 抽检样本)。"""
            n_img = 0
            counts = {k: 0 for k in YOLO_CLASSES}
            samples: list = []
            files_written: list = []      # 边导出边打包：本图已落盘待入包的文件
            if _ystop.is_set():
                return n_img, counts, samples
            try:
                d = c_map_export(mid, preview=True, cls=(mode == "cls"), no_bg=True)
                outdir = Path(d["dir"])
                mj = json.loads((outdir / "map.json").read_text(encoding="utf-8"))
                ov = d.get("overlay") or {}
                minx, miny = float(ov["minx"]), float(ov["miny"])
                iw, ih = int(ov["w"]), int(ov["h"])
                if not mj.get("foothold"):
                    _yolo_log(f"跳过 {mid}：没有 foothold")
                    return n_img, counts, samples
                base = Image.open(outdir / "preview_nobg.png").convert("RGBA")
                backs = mj.get("back") or []
                tex = R.TexStore([str(outdir / "img")])
                vr = d.get("vr") or _map_vr(outdir, mj)
            except Exception as e:                     # noqa: BLE001
                with _ylock:
                    _yjob["failed"].append([mid, str(e)])
                _yolo_log(f"跳过 {mid}：{e}")
                return n_img, counts, samples
            # train/val 按「整张地图」划分：同一张图的相邻窗口几乎一样，随机切
            # 窗口会泄漏、验证 mAP 虚高。用 id 哈希而不是 id%100 —— 怀旧服页名
            # 大量以 0000 结尾，取尾两位会整段整段落进同一侧
            split_val = True if val_only else (
                (int(hashlib.md5(mid.encode()).hexdigest()[:8], 16) % 100
                 < val_pct) if mid.isdigit() else False)
            # 平滑进度：本图窗口 done/total 挂进 inflight，c_yolo_status 把各在跑图
            # 的完成比例加起来算总百分比（整图步进 1/339 太粗，进度条像卡住）
            mi = {"done": 0, "total": 0, "frac": 0.0}
            with _ylock:
                _yjob["inflight"][mid] = mi
            for _li in range(layouts):
                li = _li + li_off
                if _ystop.is_set():
                    break
                lay = f"{mid}:l{li}"
                fixed = (windows or {}).get(mid)
                shared_im = None          # 铺满整图模式：一张全图合成供所有窗口裁
                shared_boxes: list = []
                if cover:
                    # 铺满整图（用户 2026-11-16：「地图空间原原本本完完整整照搬进
                    # 训练集」）：网格窗口铺满整张预览图，右/下贴边的窗口左移/上移
                    # 补齐不留死角；用所选分辨率（sizes[0]）保证窗口就是真实客户端
                    # 视口大小。整图只合成一份（窗口拼回去要无接缝）。
                    W0, H0 = sizes[0]
                    cols = max(1, math.ceil(iw / W0))
                    rows = max(1, math.ceil(ih / H0))
                    views = [(min(c * W0, max(0, iw - W0)),
                              min(r * H0, max(0, ih - H0)), W0, H0)
                             for r in range(rows) for c in range(cols)]
                    im = base.copy()
                    try:
                        got, mobs = _composite_mobs(ws, None, mj, im, lay, 1,
                                                cls=classic_mode,
                                                skill_hits=bool(hit_pool),
                                                hit_pool=hit_pool)
                        im = got if got is not None else im
                        if flags["drop"]:
                            got, pls_d = _composite_drops(None, mj, im, lay,
                                                          mob_places=mobs,
                                                          pile_drops=pile_drops)
                            im = got if got is not None else im
                            shared_boxes += [(2, p) for p in pls_d]
                        if flags["player"]:
                            got, _pls, _pets = _composite_players(None, mj, im, lay,
                                                           pool=ppool,
                                                           pets=flags["player"],
                                                           pet_pool=ppet,
                                                           player_range=(0, 10),
                                                           with_pet_boxes=True)
                            im = got if got is not None else im
                            shared_boxes += [(3, p) for p in _pls]
                            shared_boxes += [(4, p) for p in _pets]
                        for p in mobs:
                            t2 = tiers.get(str(p.get("kind")), "normal")
                            if t2 == "boss":
                                if flags["boss"]:
                                    shared_boxes.append((1, p))
                            elif flags["mob"]:
                                shared_boxes.append((0, p))
                        shared_im = im
                    except Exception as e:             # noqa: BLE001
                        with _ylock:
                            _yjob["failed"].append([f"{mid}l{li}", str(e)])
                        _yolo_log(f"{mid} 布局 {li} 合成失败：{e}")
                        continue
                elif fixed:
                    # 手动精调模式：窗口是用户在前端摆好的，只做图像边界钳制
                    # （导出尊重用户的最终选择）
                    views = []
                    for (l, t, W2, H2) in fixed:
                        W2, H2 = int(W2), int(H2)
                        l = max(0, min(int(l), iw - W2))
                        t = max(0, min(int(t), ih - H2))
                        views.append((l, t, W2, H2))
                else:
                    # 自动模式：按地面均布站位点，每点一个视窗（数量由地面长度定）
                    views = _yolo_views(mj, vr, minx, miny, iw, ih, sizes,
                                        f"{mid}:l{li}", base, ())
                    # 大图站位点上百个、相邻窗口重叠 ~91%（120px 步距 vs 1366px
                    # 视窗），整库导出体积/耗时爆炸 → 每布局均匀抽 max_views 个
                    # （用户 2026-11-17：339 张全导 + Kaggle 数据集 20GB 硬限制）
                    if max_views and len(views) > max_views:
                        # max_views=1 时 (max_views-1)=0 会除零，整张图直接失败
                        # （2026-11-19 验证集小样本发现；训练集 maxv 填 1 同崩）
                        if max_views == 1:
                            idx = [len(views) // 2]      # 只取中间那个窗口
                        else:
                            idx = sorted({round(i * (len(views) - 1)
                                                / (max_views - 1))
                                          for i in range(max_views)})
                        views = [views[i] for i in idx]
                with _ylock:
                    _yjob["total"] = _yjob.get("total", 0) + len(views)
                    mi["total"] += len(views)
                for vi, v in enumerate(views):
                    if _ystop.is_set():
                        break
                    l, t, W, H = v[0], v[1], v[2], v[3]
                    if shared_im is not None:
                        # 铺满整图：所有窗口裁自同一份合成（拼回无接缝）
                        img = _yolo_window(shared_im, backs, tex, l, t, W, H, minx, miny)
                        lbl, named = _yolo_label(shared_boxes, l, t, W, H,
                                                 mob_name=mobname, iname=iname)
                    else:
                        # 每个窗口独立随机合成一套怪/掉落/玩家（用户 2026-11-16：
                        # 一个点 = 一个全新视角，共享一份合成训练强度不够）
                        wlay = f"{lay}:w{vi}"
                        wim = base.copy()
                        wboxes: list = []
                        try:
                            got, mobs = _composite_mobs(ws, None, mj, wim, wlay, 1,
                                                cls=classic_mode,
                                                skill_hits=bool(hit_pool),
                                                hit_pool=hit_pool)
                            wim = got if got is not None else wim
                            if flags["drop"]:
                                got, pls_d = _composite_drops(None, mj, wim, wlay,
                                                              mob_places=mobs,
                                                              pile_drops=pile_drops)
                                wim = got if got is not None else wim
                                wboxes += [(2, p) for p in pls_d]
                            if flags["player"]:
                                got, _pls, _pets = _composite_players(None, mj, wim, wlay,
                                                               pool=ppool,
                                                               pets=flags["player"],
                                                               pet_pool=ppet,
                                                               player_range=(0, 10),
                                                               with_pet_boxes=True)
                                wim = got if got is not None else wim
                                wboxes += [(3, p) for p in _pls]
                                wboxes += [(4, p) for p in _pets]
                            for p in mobs:
                                t2 = tiers.get(str(p.get("kind")), "normal")
                                if t2 == "boss":
                                    if flags["boss"]:
                                        wboxes.append((1, p))
                                elif flags["mob"]:
                                    wboxes.append((0, p))
                        except Exception as e:         # noqa: BLE001
                            with _ylock:
                                _yjob["failed"].append([f"{mid}l{li}w{vi}", str(e)])
                            _yolo_log(f"{mid} 窗口 {vi} 合成失败：{e}")
                            bump(mi)
                            continue
                        img = _yolo_window(wim, backs, tex, l, t, W, H, minx, miny)
                        lbl, named = _yolo_label(wboxes, l, t, W, H,
                                                 mob_name=mobname, iname=iname)
                    name = f"{mid}_{li:02d}_{vi:03d}"
                    split = "val" if split_val else "train"
                    ip = (d_va if split_val else d_tr) / f"{name}.jpg"
                    lp = (l_va if split_val else l_tr) / f"{name}.txt"
                    img.save(ip, quality=88)
                    with open(lp, "w", encoding="utf-8") as fh:
                        for (c, cx, cy, bw, bh) in lbl:
                            fh.write(f"{c} {cx:.6f} {cy:.6f} {bw:.6f} {bh:.6f}\n")
                    files_written += [ip, lp]
                    # 命名标注（怪名/物品名；玩家只标类别）：annotations.jsonl 一行一图
                    with _ANN_LOCK:
                        ann.write(json.dumps(
                            {"file": f"images/{split}/{name}.jpg", "map": mid,
                             "boxes": named}, ensure_ascii=False) + "\n")
                    n_img += 1
                    for (c, *_rest) in lbl:
                        counts[YOLO_CLASSES[c]] += 1
                    if len(samples) < 16 and vi % max(1, len(views) // 4) == 0:
                        samples.append((img, lbl, W, H))
                    bump(mi)
            # inflight 的移除交给主线程和 maps+1 在同一把锁里做（见下），
            # 否则中间会露出「图已移除、完成数没加」的窗口 → 百分比回跳
            if zpath and files_written:                # 本图收尾 → 整批追加进 ZIP
                got = _yolo_zip_add(zpath, files_written, run)
                files_written.clear()
                if got:
                    with _ylock:
                        _yjob["zipped"] = _yjob.get("zipped", 0) + got
            return n_img, counts, samples

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(one_map, mid, ki): mid
                    for ki, mid in enumerate(maps) if not _ystop.is_set()}
            if _ystop.is_set():
                _yolo_log("已停止")
            done_maps = 0
            tot_img = 0
            tot_boxes = 0
            for fu in as_completed(futs):
                mid = futs[fu]
                try:
                    n_img, counts, samples = fu.result()
                except Exception as e:                 # noqa: BLE001
                    with _ylock:
                        _yjob["failed"].append([mid, str(e)])
                    _yolo_log(f"{mid} 失败：{e}")
                    n_img, counts, samples = 0, {}, []
                with _ylock:
                    # 移除在跑图 + 完成数 +1 必须同一把锁内完成，否则轮询会
                    # 撞上「已移除但没加」的中间态，百分比短暂回跳
                    _yjob["inflight"].pop(mid, None)
                    _yjob["images"] = _yjob.get("images", 0) + n_img
                    for k2, v2 in counts.items():
                        _yjob["boxes"][k2] = _yjob["boxes"].get(k2, 0) + v2
                    done_maps += 1
                    _yjob["maps"] = done_maps
                    _yjob["stage"] = f"并发×{workers} · 已完成 {done_maps}/{len(futs)} 张图"
                samples_all.extend(samples)
                tot_img += n_img
                tot_boxes += sum(counts.values())
        # 训练包 / 验证集包（IMGSZ 跟随本次导出分辨率，不要写死）+ 抽检图
        imgsz = _yolo_train_imgsz(sizes)
        if val_only:
            _yolo_valpack(run, imgsz)
        else:
            _yolo_trainpack(run, imgsz)
        _yolo_montage(samples_all, run / "_preview.jpg")
        url = _res_url(run / "_preview.jpg") if (run / "_preview.jpg").exists() else ""
        with _ylock:
            _yjob.update(running=False, stage="完成", url=url)
        ann.close()
        if zpath:
            # 兜底清扫：异常/停止导致某张图没走上「图完即入包」，这里补进去
            # （seen 集合去重，重复调用只是空转）
            rest = [p for p in run.rglob("*") if p.is_file()
                    and p.suffix.lower() in (".jpg", ".txt", ".jsonl", ".yaml",
                                             ".bat", ".ps1", ".yml")]
            _yolo_zip_add(zpath, rest, run)
            with _ylock:
                _yjob["zip"] = str(zpath)
            try:
                mb = zpath.stat().st_size / 1e9
                _yolo_log(f"ZIP 已同步完成：{zpath.name}（{mb:.2f}GB）")
            except Exception:                      # noqa: BLE001
                pass
        _yolo_log(f"完成：{tot_img} 张图 / {tot_boxes} 个框 → {run}")
        if val_only:
            _yolo_log("验证集就绪：独立 seed 合成，与训练集画面不重复；"
                      "用 dataset.yaml + best.pt 跑 yolo val 评估（见验证集说明.txt）")
        else:
            _yolo_log("训练包就绪：双击包里的 train.bat 自动装环境并开始训练")
    except Exception as e:                         # noqa: BLE001
        try:
            ann.close()
        except Exception:                          # noqa: BLE001
            pass
        with _ylock:
            _yjob.update(running=False, error=str(e), stage="失败")
        _yolo_log(f"失败：{e}")
    finally:
        # 完成 / 停止 / 异常 / 进程被杀 都会走到这里（进程被杀时线程退出，系统
        # 自动释放 ES_CONTINUOUS）；绝不能让防休眠状态残留到导出结束之后
        if keepawake:
            _pwr_end()
            with _ylock:
                _yjob["keepawake"] = "off"
            try:
                _yolo_log("导出结束，已恢复系统默认电源/休眠策略")
            except Exception:                      # noqa: BLE001
                pass


def c_yolo_status() -> dict:
    with _ylock:
        d = {**_yjob, "log": _yjob["log"][-60:]}
        # 一键导出两轮之间 _yolo_run 会短暂把 running 置 False；整体任务没到
        # done 时对外仍算 running，否则前端 yoloPoll 会停掉轮询、验证轮进度不再刷新
        if d.get("phase") and d["phase"] != "done":
            d["running"] = True
        tm = _yjob.get("total_maps") or 0
        if tm:
            # 百分比 = (已完成整图 + Σ 在跑图的图内完成比例) / 总图数
            # 16 线程在跑时每几百毫秒就有窗口落地，两位小数看着是连续走的；
            # 只按整图算会 3~5 分钟才跳一格，像卡死
            frac = 0.0
            for mi in (_yjob.get("inflight") or {}).values():
                # 用图内历史峰值，不现场 done/total 重算：total 逐布局累加，
                # 现场算会在新布局开始时从 1.0 掉回 0.5 → 整条进度回跳
                f = mi.get("frac")
                if f is None:                     # 兼容没有峰值字段的旧状态
                    t = mi.get("total") or 0
                    f = (mi.get("done") or 0) / t if t else 0.0
                frac += min(1.0, max(0.0, float(f)))
            pct = (_yjob.get("maps", 0) + frac) / tm * 100.0
            pct = min(100.0, max(0.0, pct))
            # 兜底：任何估算波动都不许让进度条往回走（多线程下最显眼）
            if _yjob.get("running"):
                pct = max(pct, float(_yjob.get("pct") or 0.0))
            if not _yjob.get("running") and not _yjob.get("error"):
                pct = 100.0
            _yjob["pct"] = round(pct, 2)
            d["pct"] = _yjob["pct"]
        else:
            d["pct"] = 100.0 if (not _yjob.get("running")
                                 and _yjob.get("images")) else 0.0
    return d


def _yolo_run_both(maps, mode, layouts, sizes, flags, max_views, val_views,
                   workers, auto_zip, keepawake, windows=None, cover=False) -> None:
    """一键导出（2026-11-19）：先出训练集，再接着出独立验证集，一次点完两个包。

    训练轮用满用户设的 layouts 套随机布局，全部写进 images/train；验证轮固定
    1 套布局、seed 从 _Y_VAL_LI_OFF 起（重新随机摆位/相机），写进 images/val。
    两轮都走 _yolo_run，各自建自己的时间戳目录、各自接管/恢复防休眠。
    """
    train = (maps, mode, layouts, sizes, 0, flags, EXPORTS / "yolo",
             windows, cover, max_views, 0, workers, auto_zip, keepawake, False)
    # 验证集分辨率必须与训练轮一致（评估指标才可比），random_size 打开时取第一个
    val = (maps, mode, 1, sizes[:1], 0, flags, EXPORTS / "yolo-val",
           None, False, val_views, _Y_VAL_LI_OFF, workers, False, keepawake, True)
    _yolo_run(*train)
    if _ystop.is_set():               # 用户点了停止：不要接着再跑一轮验证集
        with _ylock:
            _yjob.update(phase="done", running=False, stage="已停止")
        return
    with _ylock:
        train_out = _yjob.get("out", "")
        n_train = _yjob.get("images", 0)
        # 切轮：_yolo_run 内部会重置计数，pct 必须一起归零，否则「进度不许回跳」
        # 的兜底会把上一轮的 100% 钉住，验证轮进度条永远不动
        _yjob.update(phase="val", running=True, stage="验证集启动", pct=0.0,
                     out_train=train_out, n_train_img=n_train, kind="both")
    _yolo_log(f"训练集完成（{n_train} 张）；接着导出独立验证集：1 套布局 / "
              f"每布局 {val_views or '不限'} 窗，独立 seed 与训练集画面不重复")
    _yolo_run(*val)
    with _ylock:
        _yjob.update(phase="done", out_val=_yjob.get("out", ""),
                     out_train=train_out, n_train_img=n_train)


def c_yolo_export(body: dict) -> dict:
    maps = [str(m).strip() for m in (body.get("maps") or []) if str(m).strip()]
    if not maps:
        raise CliError("maps 必选：要导哪些地图 id（前端把筛选后的列表传上来）", 2)
    with _ylock:
        if _yjob["running"]:
            raise CliError("上一轮还在跑：先等它结束或点「停止」", 1)
    layouts = max(1, min(8, int(body.get("layouts") or 2)))
    # 用户 2026-11-17：训练集内部不再切同分布 val（那样 mAP 虚高）；2026-11-19
    # 起改为一键导出时另跑一轮独立 seed 的验证集（见 _yolo_run_both）：所有
    # 随机布局套数都留给训练集，验证集固定只用 1 套独立布局。
    res = str(body.get("size") or "1366x768")
    try:
        W, H = (int(x) for x in res.lower().split("x"))
    except Exception:                              # noqa: BLE001
        W, H = VIEW_W, VIEW_H
    sizes = [(W, H)]
    if body.get("random_size"):
        # 可选分辨率：1366×768 客户端画面 / 736×736（宽高都是 32 倍数，imgsz 零缩放）
        sizes = [(1366, 768), (736, 736)]
    flags = {k: bool(body.get(k, True)) for k in ("mob", "boss", "drop", "player")}
    if not any(flags.values()):
        raise CliError("至少选一个类别", 2)
    flags["skill_hit"] = bool(body.get("skill_hit", True))
    flags["drop_pile"] = bool(body.get("drop_pile", True))
    # 手动精调窗口：{地图id: [[left, top, W, H], ...]}（前端 YOLO 面板拖好的）
    windows: dict = {}
    for k, v in (body.get("windows") or {}).items():
        k = str(k).strip()
        if k not in maps:
            continue
        ws = []
        for it in (v or []):
            try:
                l, t, W2, H2 = (int(round(float(x))) for x in it[:4])
            except Exception:                      # noqa: BLE001
                continue
            if W2 < 64 or H2 < 64:
                continue
            ws.append([l, t, W2, H2])
        if ws:
            windows[k] = ws
    mode = "cls" if body.get("cls") else "mod"
    cover = bool(body.get("cover"))          # 铺满整图：网格窗口盖住每张图全部画面
    # 自动采样每布局窗口数封顶（0=不限）：站位步距 120px、视窗 1366px，相邻窗口
    # 重叠 91%，封顶 32 几乎不损失信息，整库 339 张导出体积/耗时才可控。
    # 注意 0 是合法值（不限），不能写 `or 32` 兜底吞掉
    _mv = body.get("max_views")
    max_views = max(0, min(64, int(_mv))) if _mv not in (None, "") else 32
    # 并发线程数（2026-11-17 加）：同时合成几张地图。随机坐标由 seed 决定不受
    # 并发影响；线程多主要吃内存（每线程一张整图底图 + 纹理库）
    workers = max(1, min(16, int(body.get("workers") or 4)))
    # 边导出边打包（2026-11-18）：每张图落盘即追加进 .exports/yolo/<轮次>.zip，
    # 导出结束 ZIP 已经就绪，省掉事后全量压缩那一趟
    auto_zip = bool(body.get("auto_zip"))
    # 阻止系统休眠（2026-11-18）：挂机几小时的导出最怕空闲睡眠把线程全冻住。
    # 默认开；老前端不传这个字段也能生效（False 才关）
    keepawake = bool(body.get("keepawake", True))
    # 一键导出同时产出独立验证集：每布局窗口数单独设（0=不限，不能用 or 兜底吞 0）
    _vv = body.get("val_views")
    val_views = max(0, min(64, int(_vv))) if _vv not in (None, "") else 8
    _ystop.clear()
    with _ylock:
        _yjob.update(running=True, error="", stage="启动", done=0,
                     total=0, log=[], out="", url="", zip="", zipped=0,
                     pct=0.0, inflight={}, keepawake="off", kind="both",
                     phase="train", out_train="", out_val="", n_train_img=0,
                     images=0, maps=0, total_maps=len(maps),
                     boxes={k: 0 for k in YOLO_CLASSES},
                     failed=[])
    threading.Thread(target=_yolo_run_both,
                     args=(maps, mode, layouts, sizes, flags, max_views,
                           val_views, workers, auto_zip, keepawake,
                           windows, cover),
                     daemon=True).start()
    return {"started": True, "kind": "both", "maps": len(maps),
            "auto_zip": auto_zip, "keepawake": keepawake,
            "total": 0, "layouts": layouts, "val_views": val_views,
            "sizes": sizes, "workers": workers,
            "skill_hit": flags["skill_hit"], "drop_pile": flags["drop_pile"]}


# 验证集布局序号从 9000 起：训练集 li 只在 0..8，seed 绝不重合，保证验证画面
# 是重新随机摆位/重新采样相机的独立样本，而不是同分布切分。
_Y_VAL_LI_OFF = 9000


def c_yolo_export_val(body: dict) -> dict:
    """一键导出独立验证集（用户 2026-11-19）。沿用导出配置的分辨率/类别/并发，
    但布局固定 1 套、seed 从 _Y_VAL_LI_OFF 起、全部写 images/val、输出到
    .exports/yolo-val/<时间戳>/。与训练导出共用 _yjob 进度与停止按钮。"""
    maps = [str(m).strip() for m in (body.get("maps") or []) if str(m).strip()]
    if not maps:
        raise CliError("maps 必选：要拿哪些地图生成验证集", 2)
    with _ylock:
        if _yjob["running"]:
            raise CliError("上一轮还在跑：先等它结束或点「停止」", 1)
    mode = "cls" if body.get("cls") else "mod"
    # 分辨率必须跟随导出配置（= 训练集分辨率），否则训后评估指标不可比
    res = str(body.get("size") or "736x736")
    try:
        W, H = (int(x) for x in res.lower().split("x"))
    except Exception:                              # noqa: BLE001
        W, H = 736, 736
    flags = {k: bool(body.get(k, True)) for k in ("mob", "boss", "drop", "player")}
    if not any(flags.values()):
        raise CliError("至少选一个类别", 2)
    flags["skill_hit"] = bool(body.get("skill_hit", True))
    flags["drop_pile"] = bool(body.get("drop_pile", True))
    _vv = body.get("val_views")
    val_views = max(0, min(64, int(_vv))) if _vv not in (None, "") else 8
    workers = max(1, min(16, int(body.get("workers") or 4)))
    keepawake = bool(body.get("keepawake", True))
    auto_zip = bool(body.get("auto_zip"))
    _ystop.clear()
    with _ylock:
        _yjob.update(running=True, error="", stage="启动", done=0,
                     total=0, log=[], out="", url="", zip="", zipped=0,
                     pct=0.0, inflight={}, keepawake="off", kind="val",
                     phase="", out_train="", out_val="", n_train_img=0,
                     images=0, maps=0, total_maps=len(maps),
                     boxes={k: 0 for k in YOLO_CLASSES}, failed=[])
    threading.Thread(
        target=_yolo_run,
        args=(maps, mode, 1, [(W, H)], 0, flags, EXPORTS / "yolo-val",
              None, False, val_views, _Y_VAL_LI_OFF, workers,
              auto_zip, keepawake, True),
        daemon=True).start()
    return {"started": True, "kind": "val", "maps": len(maps),
            "size": f"{W}x{H}", "val_views": val_views,
            "layouts": 1, "workers": workers, "skill_hit": flags["skill_hit"],
            "drop_pile": flags["drop_pile"],
            "out_root": str(EXPORTS / "yolo-val")}


def c_yolo_stop() -> dict:
    _ystop.set()
    return {"stopping": True}


# ---------------------------------------------------------------- CLI 出口

def _out(data: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        # 人类可读摘要：一层 key→值，列表给长度
        for k, v in data.items():
            if isinstance(v, list):
                n = len(v)
                print(f"{k}: {n} 项" + (f"  （示例: {v[0]}）" if v and not isinstance(v[0], dict) else ""))
            elif isinstance(v, dict):
                print(f"{k}: {json.dumps(v, ensure_ascii=False)[:200]}")
            else:
                print(f"{k}: {v}")


# ---------------------------------------------------------------- web 适配层
# 同一套 API 约定（wztool web 供页面/本地程序调用；自动化请优先用子命令）。
# stdlib http.server，无第三方依赖。

import http.server
import socket
import urllib.parse
import urllib.request


class _Server(http.server.ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 允许两个进程绑同一个端口，新旧服务各接一半请求
    # → 页面一会儿新一会儿旧（"功能怎么不见了"）。关掉，第二个实例直接失败。
    allow_reuse_address = False
    daemon_threads = True


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "wztool"

    def log_message(self, fmt, *args):       # 静默访问日志
        pass

    # ---- 基础 ----
    def _send_json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, p: Path, mime: str) -> None:
        if not p.is_file():
            self._send_json(404, {"detail": "not found"})
            return
        self._send_bytes(p.read_bytes(), mime)

    def _send_bytes(self, body: bytes, mime: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass                      # 浏览器中途取消图片请求：连接没了，安静跳过

    def _api(self, fn, *a, **kw):
        try:
            self._send_json(200, fn(*a, **kw))
        except CliError as e:
            self._send_json(400 if e.code == 2 else 500, {"detail": str(e)})
        except Exception as e:               # noqa: BLE001
            self._send_json(500, {"detail": str(e)})

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # ---- 路由 ----
    # POST-only 路由集合：GET 打过来回 405（与旧 FastAPI 行为一致），别的才 404
    _POST_ONLY = {"/api/browse", "/api/pickdir", "/api/scan", "/api/convert", "/api/reconvert",
                  "/api/clsbuild", "/api/clsimgsearch",
                  "/api/mob/export", "/api/mob/features",
                      "/api/skill/hits", "/api/skill/hit-index",
                  "/api/char/render", "/api/char/export",
                  "/api/map/export", "/api/map/pathdata", "/api/map/imgsearch",
                  "/api/map/pathdata/all",
                  "/api/export/clear-cache",
                  "/api/yolo/export", "/api/yolo/export-val", "/api/yolo/stop",
                  "/api/ppool/add", "/api/cls/asset/export",
                  "/api/cls/assets/export", "/api/cls/character/random",
                  "/api/cls/character/compose", "/api/cls/character/export"}

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        if path == "/" or path == "/index.html":
            self._send_file(WEBUI / "cli.html", "text/html; charset=utf-8")
        elif path == "/api/state":
            self._api(c_state)
        elif path == "/api/ppool/list":
            self._api(c_ppool_list)
        elif path == "/api/ui":
            self._api(c_ui)
        elif path == "/api/job":
            self._api(c_job)
        elif path == "/api/progress":
            self._api(c_progress)
        elif path == "/api/mobs":
            self._api(c_mobs)
        elif path == "/api/pets":
            self._api(c_pet_list)
        elif path.startswith("/api/pet/frames/"):
            self._api(c_pet_frames, path.rsplit("/", 1)[-1])
        elif path == "/api/mobmaps":
            self._api(c_mobmaps)
        elif path.startswith("/api/mob/icon/"):
            self._api(c_mob_icon, path.rsplit("/", 1)[-1])
        elif path.startswith("/api/npc/icon/"):
            qs = urllib.parse.parse_qs(u.query)
            self._api(c_npc_icon, path.rsplit("/", 1)[-1],
                      (qs.get("cls") or ["0"])[0] in ("1", "true", "yes"))
        elif path.startswith("/api/mob/") and path.endswith("/maps"):
            self._api(c_mob_maps, path[len("/api/mob/"):-len("/maps")])
        elif path == "/api/maps":
            self._api(c_maps)
        elif path == "/api/map/pathdata/status":
            self._api(c_pathdata_status)
        elif path == "/api/skill/jobs":
            self._api(c_skill_jobs)
        elif path == "/api/skill/list":
            qs = urllib.parse.parse_qs(u.query)
            self._api(c_skill_list, (qs.get("job") or [""])[0])
        elif path == "/api/skill/frames":
            qs = urllib.parse.parse_qs(u.query)
            self._api(c_skill_export, (qs.get("job") or [""])[0],
                      (qs.get("skill") or [""])[0])
        elif path == "/api/dmg/sets":
            qs = urllib.parse.parse_qs(u.query)
            self._api(c_dmg_sets, (qs.get("cls") or ["0"])[0] in ("1", "true", "yes"))
        elif path == "/api/char/parts":
            qs = urllib.parse.parse_qs(u.query)
            self._api(c_char_parts, (qs.get("cat") or ["hair"])[0])
        elif path == "/api/char/players":
            self._api(c_char_players)
        elif path.startswith("/api/char/icon/"):
            rest = path[len("/api/char/icon/"):]
            cat, _, iid = rest.partition("/")
            try:
                self._send_file(c_char_icon(cat, iid), "image/png")
            except CliError as e:
                self._send_json(404, {"detail": str(e)})
            except Exception:                 # noqa: BLE001
                self._send_json(404, {"detail": "no icon"})
        elif path == "/api/map/imgindex":
            self._api(c_map_imgindex)
        elif path == "/api/clsimgindex":
            self._api(c_cls_imgindex)
        elif path == "/api/cls/maps":
            self._api(c_cls_maps)
        elif path == "/api/cls/icons":
            self._api(c_cls_icons)
        elif path == "/api/cls/drops":
            self._api(c_cls_drops)
        elif path.startswith("/api/cls/icon/"):
            try:
                self._send_file(c_cls_icon_png(path.rsplit("/", 1)[-1]),
                                "image/png")
            except CliError as e:
                self._send_json(404, {"detail": str(e)})
            except Exception:                 # noqa: BLE001
                self._send_json(404, {"detail": "no icon"})
        elif path == "/api/cls/tables":
            self._api(c_cls_tables)
        elif path == "/api/cls/assets":
            qs = urllib.parse.parse_qs(u.query)
            self._api(c_cls_assets, (qs.get("cat") or ["mob"])[0],
                      (qs.get("group") or [""])[0], (qs.get("q") or [""])[0])
        elif path == "/api/cls/asset":
            qs = urllib.parse.parse_qs(u.query)
            self._api(c_cls_asset_detail, (qs.get("cat") or ["mob"])[0],
                      (qs.get("group") or [""])[0], (qs.get("id") or [""])[0])
        elif path == "/api/cls/frame":
            qs = urllib.parse.parse_qs(u.query)
            try:
                self._send_file(c_cls_frame_png((qs.get("k") or [""])[0]),
                                "image/png")
            except CliError as e:
                self._send_json(404, {"detail": str(e)})
            except Exception:                  # noqa: BLE001
                self._send_json(404, {"detail": "no frame"})
        elif path == "/api/cls/character/frame":
            qs = urllib.parse.parse_qs(u.query)
            try:
                self._send_file(
                    c_cls_character_frame((qs.get("d") or [""])[0],
                                          int((qs.get("i") or ["0"])[0])),
                    "image/png")
            except CliError as e:
                self._send_json(404, {"detail": str(e)})
            except Exception:                  # noqa: BLE001
                self._send_json(404, {"detail": "no character frame"})
        elif path == "/api/yolo/status":
            self._api(c_yolo_status)
        elif path == "/api/yolo/windows":
            qs = urllib.parse.parse_qs(u.query)
            self._api(_yolo_windows_query,
                      (qs.get("id") or [""])[0],
                      (qs.get("size") or [""])[0],
                      (qs.get("cls") or [""])[0] in ("1", "true", "yes"))
        elif path == "/api/yolo/composite-info":
            qs = urllib.parse.parse_qs(u.query)
            mid = (qs.get("id") or [""])[0].strip()
            if not re.fullmatch(r"\d{1,9}", mid):
                self._send_json(400, {"detail": "地图 id 应该是数字"})
                return
            rect = [(qs.get(k) or [""])[0] for k in ("l", "t", "w", "h")]
            coords = []
            if all(rect):
                try:
                    coords = [max(0, int(float(x))) for x in rect]
                except (TypeError, ValueError):
                    coords = []
            self._api(_yolo_composite_info, mid,
                      (qs.get("cls") or ["0"])[0] in ("1", "true", "yes"),
                      (qs.get("seed") or [""])[0],
                      (qs.get("hit") or ["0"])[0] in ("1", "true", "yes"),
                      *(coords if len(coords) == 4 else [None, None, None, None]))
        elif path == "/api/yolo/composite":
            # 精调页「实时画面」：整图合成（mobs+drops+0~5 玩家，seed 定布局）。
            # 带 l/t/w/h 时返回该窗口的裁剪画面（含背景视差层），seed 按窗口带
            # 序号 —— 每个红点一套独立随机的怪/掉落/玩家（与导出同规则）
            qs = urllib.parse.parse_qs(u.query)
            mid = (qs.get("id") or [""])[0]
            if not re.fullmatch(r"\d{1,9}", mid.strip()):
                self._send_json(400, {"detail": "地图 id 应该是数字"})
                return
            try:
                val = _yolo_composite(mid.strip(),
                                      (qs.get("cls") or ["0"])[0] in ("1", "true", "yes"),
                                      (qs.get("seed") or [""])[0],
                                      (qs.get("hit") or ["0"])[0] in ("1", "true", "yes"),
                                      (qs.get("pile") or ["0"])[0] in ("1", "true", "yes"))
                im, backs, tex = val[0], val[1], val[2]
                minx, miny = val[3], val[4]
                rect = [(qs.get(k) or [""])[0] for k in ("l", "t", "w", "h")]
                if all(rect):
                    l, t, W, H = (max(0, int(float(x))) for x in rect)
                    im = _yolo_window(im, backs, tex, l, t, W, H, minx, miny)
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "PNG")
                self._send_bytes(buf.getvalue(), "image/png")
            except CliError as e:
                self._send_json(400, {"detail": str(e)})
            except Exception as e:             # noqa: BLE001
                self._send_json(500, {"detail": str(e)})
        elif path.startswith("/preview/"):
            self._send_file(CACHE / urllib.parse.unquote(path[len("/preview/"):]),
                            "image/png")
        elif path == "/portal-sheet":
            p = PORTAL_SHEET if PORTAL_SHEET.is_file() else WEBUI / "assets" / "portal" / "portal-sheet.png"
            self._send_file(p, "image/png")
        elif path.startswith("/exports/"):
            self._send_file(EXPORTS / urllib.parse.unquote(path[len("/exports/"):]),
                            "image/png")
        elif path.startswith("/webui/"):
            mime = {"png": "image/png", "css": "text/css", "js": "text/javascript",
                    "html": "text/html", "txt": "text/plain"}.get(path.rsplit(".", 1)[-1], "application/octet-stream")
            self._send_file(WEBUI / urllib.parse.unquote(path[len("/webui/"):]), mime)
        elif path in self._POST_ONLY:
            self._send_json(405, {"detail": f"Method Not Allowed: {path} 是 POST 接口"})
        else:
            self._send_json(404, {"detail": f"no route: {path}"})

    def do_POST(self):
        path = self.path.split("?")[0]
        b = self._body()
        if path == "/api/browse":
            self._api(c_browse, b.get("path") or "")
        elif path == "/api/pickdir":
            self._api(c_pickdir, str(b.get("path") or ""))
        elif path == "/api/scan":
            if not b.get("path"):
                self._send_json(400, {"detail": "path 必填"})
                return
            self._api(c_workspace, b["path"])
        elif path == "/api/convert":
            self._api(_web_convert, b.get("files") or [], bool(b.get("force")), str(b.get("mode") or "both"))
        elif path == "/api/reconvert":
            self._api(_web_reconvert)
        elif path == "/api/clsbuild":
            self._api(_web_clsbuild)
        elif path == "/api/clsimgsearch":
            img = b.get("image")
            if not img:
                self._send_json(400, {"detail": "image 必填（base64 截图）"})
                return
            self._api(c_cls_imgsearch, str(img))
        elif path == "/api/pet/export":
            self._api(c_pet_export, str(b.get("only") or ""),
                      bool(b.get("icons_only")), bool(b.get("no_icons")),
                      bool(b.get("stand_only")), bool(b.get("first_frame")),
                      bool(b.get("flat")), not bool(b.get("unnamed")))
        elif path == "/api/cls/asset/export":
            self._api(c_cls_asset_export, str(b.get("cat") or ""),
                      str(b.get("group") or ""), str(b.get("id") or ""),
                      str(b.get("layer") or ""))
        elif path == "/api/cls/assets/export":
            self._api(c_cls_assets_export_all_start,
                      str(b.get("cat") or ""), str(b.get("group") or ""))
        elif path == "/api/cls/character/random":
            self._api(c_cls_character_random, str(b.get("action") or ""))
        elif path == "/api/cls/character/compose":
            self._api(c_cls_character_compose, b.get("spec") or {},
                      str(b.get("action") or ""))
        elif path == "/api/cls/character/export":
            self._api(c_cls_character_export, b.get("spec") or {},
                      str(b.get("action") or ""))
        elif path == "/api/mob/export":
            self._api(c_mob_export, str(b.get("raw") or ""), bool(b.get("preview")))
        elif path == "/api/mob/features":
            self._api(c_mob_features_start)
        elif path == "/api/char/render":
            self._api(c_char_render, b)
        elif path == "/api/skill/export":
            self._api(c_skill_export_to, str(b.get("job") or ""),
                      str(b.get("skill") or ""))
        elif path == "/api/skill/hits":
            self._api(c_skill_export_hits, str(b.get("job") or ""),
                      str(b.get("skill") or ""))
        elif path == "/api/skill/hit-index":
            self._api(c_skill_hit_index)
        elif path == "/api/dmg/sets":
            self._api(c_dmg_sets)
        elif path == "/api/dmg/export":
            self._api(c_dmg_export_to, str(b.get("set") or ""),
                      bool(b.get("cls")))
        elif path == "/api/ppool/add":
            self._api(c_ppool_add, b)
        elif path == "/api/char/export":
            self._api(c_char_export, b)
        elif path == "/api/map/export":
            vp = b.get("view")      # 导出窗口左上角世界坐标 {x, y}；缺省地图正中
            view = None
            if isinstance(vp, dict) and "x" in vp and "y" in vp:
                try:
                    view = (float(vp["x"]), float(vp["y"]))
                except (TypeError, ValueError):
                    view = None
            self._api(c_map_export, str(b.get("id") or ""),
                      bool(b.get("preview")), bool(b.get("mobs")),
                      int(b.get("density") or 1), view,
                      str(b["seed"]) if b.get("seed") else None,
                      no_bg=bool(b.get("no_bg")),
                      cls=bool(b.get("cls")),
                      drops=bool(b.get("drops")),
                      players=bool(b.get("players")))
        elif path == "/api/map/pathdata":
            self._api(c_map_pathdata, str(b.get("id") or ""),
                      bool(b.get("cls")), str(b.get("out") or ""))
        elif path == "/api/map/pathdata/all":
            self._api(c_pathdata_export_all, b)
        elif path == "/api/map/pathdata/status":
            self._api(c_pathdata_status)
        elif path == "/api/map/imgsearch":
            img = b.get("image")
            if not img:
                self._send_json(400, {"detail": "image 必填（base64 截图）"})
                return
            self._api(c_map_imgsearch, str(img))
        elif path == "/api/export/clear-cache":
            self._api(c_clear_cache)
        elif path == "/api/yolo/export":
            self._api(c_yolo_export, b)
        elif path == "/api/yolo/export-val":
            self._api(c_yolo_export_val, b)
        elif path == "/api/yolo/stop":
            self._api(c_yolo_stop)
        elif path in ("/api/state", "/api/job", "/api/mobs", "/api/maps",
                      "/api/char/parts", "/api/char/players",
                      "/api/skill/jobs", "/api/skill/list",
                      "/api/skill/frames", "/api/dmg/sets",
                      "/api/cls/assets", "/api/cls/asset", "/api/cls/frame") \
                or path.startswith("/api/mob/icon/") \
                or (path.startswith("/api/mob/") and path.endswith("/maps")):
            self._send_json(405, {"detail": f"Method Not Allowed: {path} 是 GET 接口"})
        else:
            self._send_json(404, {"detail": f"no route: {path}"})


def _web_convert(names: list[str], force: bool, mode: str = "both") -> dict:
    """Web 转换入口。mode=cn 只转国服，cls 只建怀旧服，both 两者都补。"""
    mode = (mode or "both").lower()
    if mode not in ("cn", "cls", "both"):
        raise CliError(f"未知转换模式：{mode}", 1)
    if mode != "cls":
        _need_tools()

    want_cn = mode in ("cn", "both")
    want_cls = mode in ("cls", "both")

    cls_todo = False
    wzjs_todo = False
    assets_todo = False
    icons_todo = False
    frames_todo = False
    if want_cls and _cls_w_dir() is not None:
        cls_todo = not _cls_ready() and not _clsjob["running"]
        wzjs_todo = not _wzjs_ready() and not _wzjsjob["running"]
        assets_todo = not _cls_assets_ready() and not _assetsjob["running"]
        icons_todo = not _cls_icons_ready() and not _iconsjob["running"]
        frames_todo = (assets_todo or not _cls_frame_cache_ready()) \
            and not _framejob["running"]

    cn_todo: list[str] | None = None
    legacy_todo: list[Path] = []
    dmg_todo = False
    pool_todo = False
    mapall_todo = False
    mapinfo_todo = False

    if want_cn:
        if _cn_mode() is not None:
            cn_paths = {
                "String.nx": CN_NX / "String.nx",
                "Map.nx": CN_NX / "Map.nx",
                "Mob.nx": CN_NX / "Mob.nx",
                "Npc.nx": CN_NX / "Npc.nx",
                "Character.nx": CN_NX / "Character.nx",
                "Skill.nx": CN_NX / "Skill.nx",
                "Pet.nx": CN_NX / "Pet.nx",
            }
            cn_todo = [n for n in cn_paths if not cn_paths[n].exists()]
            dmg_todo = _dmg_effect_dir() is not None and not _dmg_ready()
            # 老工作区没有 Character.nx 时 available=false，不把外观池算进任务。
            pool_todo = not _player_pool_ready()
            if (_nx_dir() / "Map.nx").exists():
                mapall_todo = bool(_map_all_pending())
            else:
                mapall_todo = "Map.nx" in cn_todo
            mapinfo_todo = ((_nx_dir() / "Map.nx").exists()
                            and not _map_info_ready()) or "Map.nx" in cn_todo
        else:
            legacy_todo = _convert_pick(_need_ws(), names, force)
    else:
        # 让 work() 走国服分支但不执行任何国服步骤，只跑怀旧服缓存。
        cn_todo = []

    if not (cn_todo or legacy_todo or cls_todo or wzjs_todo or assets_todo
            or icons_todo or frames_todo or dmg_todo or pool_todo
            or mapall_todo or mapinfo_todo):
        busy_cls = ((_clsjob["running"] or _wzjsjob["running"]
                     or _assetsjob["running"] or _iconsjob["running"]
                     or _framejob["running"])
                    and mode in ("cls", "both"))
        done = {"cn": "国服数据已转换完成",
                "cls": "怀旧服素材正在转换中" if busy_cls else "怀旧服素材已就绪",
                "both": "所有数据已转换完成"}[mode]
        return {"started": False, "message": done}

    total = len(cn_todo) if cn_todo is not None else len(legacy_todo)
    if cls_todo:
        total += 1
    if wzjs_todo:
        total += 1
    if assets_todo:
        total += 1
    if icons_todo:
        total += 1
    if frames_todo:
        total += 1
    if dmg_todo:
        total += 1
    if mapall_todo:
        total += 1
    if mapinfo_todo:
        total += 1
    if pool_todo:
        total += 1
    with _lock:
        if _job["running"]:
            raise CliError("已有转换任务，请等它结束", 1)
        _job.update(id=_job["id"] + 1, running=True, log=[], done=0,
                    total=total, stage="", frac=0.0, error="")

    def work():
        try:
            if cn_todo is not None:
                if cn_todo:
                    c_convert_cn(lambda t: _job["log"].append(t), cn_todo,
                                 prog=lambda stage, done, frac=0.0:
                                 _job.update(stage=stage, done=done, frac=frac))
                _job.update(stage="", done=len(cn_todo), frac=0.0)
                if cls_todo:
                    _job["log"].append("转换完成，接着构建怀旧服小地图库…")
                    _cls_build()
                    _job["done"] += 1
                if wzjs_todo:
                    _job["log"].append(
                        "接着构建怀旧服大图库（WZJS 1750 张地图 → 可渲染缓存，"
                        "转过的图会自动跳过）…")
                    _wzjs_build(log=lambda t: _job["log"].append(t))
                    if _wzjsjob["error"]:
                        _job["log"].append(f"怀旧服大图库出错：{_wzjsjob['error']}")
                    _job["done"] += 1
                if assets_todo:
                    _job["log"].append(
                        "接着转换怀旧服素材目录（人物 / 怪物 / 宠物 / 技能 / 特效）…")
                    _cls_assets_build(log=lambda t: _job["log"].append(t))
                    if _assetsjob["error"]:
                        _job["log"].append(f"怀旧服素材目录出错：{_assetsjob['error']}")
                    _job["done"] += 1
                if icons_todo:
                    _job["log"].append("接着提取怀旧服掉落物图标（图鉴与地图掉落合成用）…")
                    _cls_icons_build(log=lambda t: _job["log"].append(t))
                    if _iconsjob["error"]:
                        _job["log"].append(f"掉落图标提取出错：{_iconsjob['error']}")
                    _job["done"] += 1
                if frames_todo:
                    _job["log"].append(
                        "接着缓存怀旧服全部素材帧（人物 / 怪物 / 宠物 / 技能 / 特效）…")
                    _cls_frame_cache_build(log=lambda t: _job["log"].append(t))
                    if _framejob["error"]:
                        _job["log"].append(f"素材帧缓存出错：{_framejob['error']}")
                    _job["done"] += 1
                if dmg_todo:
                    _job["log"].append("接着提取伤害数字库（Effect/BasicEff）…")
                    _dmg_build(lambda t: _job["log"].append(t),
                               stage=lambda t: _job.update(stage=t, frac=0.0))
                if mapinfo_todo:
                    try:
                        _map_info_table(log=lambda t: _job["log"].append(t))
                    except Exception as exc:      # noqa: BLE001
                        _job["log"].append(f"现代地图等级表失败：{exc}（列表仍可用，只是不显示等级）")
                    _job["done"] += 1
                if mapall_todo:
                    _job["log"].append(
                        "接着全量预热地图预览缓存：以后打开任意地图无需等待渲染。"
                        "若现在退出，下次打开地图仍会按需生成。")
                    try:
                        c_map_all(2,
                                  log=lambda t: _job["log"].append(t),
                                  prog=lambda stage, frac:
                                  _job.update(stage=stage, frac=frac))
                    finally:
                        _job.update(stage="", frac=0.0)
            else:
                for wz in legacy_todo:
                    _convert_one(wz, lambda t: _job["log"].append(t))
                    _job["done"] += 1
                if wzjs_todo:
                    _job["log"].append(
                        "转换完成，接着构建怀旧服大图库（WZJS 1750 张地图 → "
                        "可渲染缓存，转过的图会自动跳过）")
                    _wzjs_build(log=lambda t: _job["log"].append(t))
                    if _wzjsjob["error"]:
                        _job["log"].append(f"怀旧服大图库出错：{_wzjsjob['error']}")
                    _job["done"] += 1
                if assets_todo:
                    _job["log"].append(
                        "接着转换怀旧服素材目录（人物 / 怪物 / 宠物 / 技能 / 特效）…")
                    _cls_assets_build(log=lambda t: _job["log"].append(t))
                    if _assetsjob["error"]:
                        _job["log"].append(f"怀旧服素材目录出错：{_assetsjob['error']}")
                    _job["done"] += 1
                if icons_todo:
                    _job["log"].append("接着提取怀旧服掉落物图标（图鉴与地图掉落合成用）…")
                    _cls_icons_build(log=lambda t: _job["log"].append(t))
                    if _iconsjob["error"]:
                        _job["log"].append(f"掉落图标提取出错：{_iconsjob['error']}")
                    _job["done"] += 1
                if frames_todo:
                    _job["log"].append(
                        "接着缓存怀旧服全部素材帧（人物 / 怪物 / 宠物 / 技能 / 特效）…")
                    _cls_frame_cache_build(log=lambda t: _job["log"].append(t))
                    if _framejob["error"]:
                        _job["log"].append(f"素材帧缓存出错：{_framejob['error']}")
                    _job["done"] += 1
            if pool_todo:
                _job["log"].append(
                    "接着预渲染玩家外观池（YOLO 导出每窗口读现成 PNG，"
                    "第一次建库后台跑 500 套约 2~3 分钟）…")
                try:
                    _player_pool_build(
                        log=lambda t: _job["log"].append(t),
                        prog=lambda done, tot: _job.update(
                            stage=f"玩家外观池 {done}/{tot}", frac=done / max(1, tot)))
                except Exception as exc:      # noqa: BLE001
                    _job["log"].append(f"玩家外观池构建失败：{exc}（导出仍可跑，会慢些）")
                _job["done"] += 1
                _job.update(stage="", frac=0.0)
            _job.update(stage="", done=_job["total"], frac=0.0)
            _job["log"].append("全部完成 ✔")
            minimap_warmup(delay=1.0)
        except Exception as exc:              # noqa: BLE001
            _job["error"] = str(exc)
            _job["log"].append(f"出错：{exc}")
        finally:
            _job["running"] = False
            _lists.clear()

    threading.Thread(target=work, daemon=True).start()
    return {"started": True, "total": total, "job": _job["id"]}


def c_progress() -> dict:
    """WebUI 进度条数据源：转换 / 小地图索引 / 兜底生成 / 怀旧服小地图库 四段进度。"""
    try:
        ready = _minimap_ready()
    except Exception:                          # noqa: BLE001
        ready = False
    return {
        # 重新转换时 _job 会一直 running，但真正的进度在 minimap / auto 段，
        # 这里让位，否则前端会卡在「转换 0/0」的无限转圈上。
        "convert": {"running": _job["running"]
                    and not (_mmjob["running"] or _mmauto["running"]),
                    "done": _job["done"],
                    "total": _job["total"], "stage": _job.get("stage", ""),
                    "frac": _job.get("frac", 0.0),
                    "error": _job["error"]},
        "minimap": {"running": _mmjob["running"], "done": _mmjob.get("done", 0),
                    "total": _mmjob.get("total", 0), "stage": _mmjob.get("stage", ""),
                    "error": _mmjob["error"]},
        "auto": {"running": _mmauto["running"], "done": _mmauto["done"],
                 "total": _mmauto["total"], "stage": "兜底小地图（1×1 退化图）"},
        "cls": {"running": _clsjob["running"], "done": _clsjob.get("done", 0),
                "total": _clsjob.get("total", 0), "stage": _clsjob.get("stage", ""),
                "error": _clsjob["error"], "ready": _cls_ready()},
        "clsmap": {"running": _wzjsjob["running"], "done": _wzjsjob.get("done", 0),
                   "total": _wzjsjob.get("total", 0), "stage": _wzjsjob.get("stage", ""),
                   "error": _wzjsjob["error"], "ready": _wzjs_ready()},
        "assets": {"running": _assetsjob["running"], "done": _assetsjob.get("done", 0),
                   "total": _assetsjob.get("total", 0),
                   "stage": _assetsjob.get("stage", ""),
                   "error": _assetsjob.get("error", ""),
                   "ready": _cls_assets_ready()},
        "icons": {"running": _iconsjob["running"],
                  "done": _iconsjob.get("done", 0),
                  "total": _iconsjob.get("total", 0),
                  "stage": _iconsjob.get("stage", ""),
                  "error": _iconsjob.get("error", ""),
                  "ready": _cls_icons_ready()},
        "frames": {"running": _framejob["running"],
                   "done": _framejob.get("done", 0),
                   "total": _framejob.get("total", 0),
                   "stage": _framejob.get("stage", ""),
                   "error": _framejob.get("error", ""),
                   "ready": _cls_frame_cache_ready()},
        "assetx": {"running": _assetxjob["running"],
                   "done": _assetxjob.get("done", 0),
                   "total": _assetxjob.get("total", 0),
                   "stage": _assetxjob.get("stage", ""),
                   "error": _assetxjob.get("error", ""),
                   "result": _assetxjob.get("result")},
        "feat": {"running": _featjob["running"], "done": _featjob["done"],
                 "total": _featjob["total"], "stage": _featjob["stage"],
                 "error": _featjob["error"], "result": _featjob["result"]},
        "ready": ready,
    }


def _web_reconvert() -> dict:
    """WebUI「重新转换」：补齐缺失的国服 .nx，然后强制重建全库小地图库
    （mini-all + 兜底生成 + 识别签名）——把 .cache\\minimap 删掉也能一键恢复。
    后台线程跑，前端轮询 /api/progress。"""
    if _cn_mode() is None:
        raise CliError("「重新转换」只对国服官方数据源生效", 1)
    _need_tools()
    with _lock:
        if _job["running"]:
            raise CliError("已有转换任务在跑，等它完成", 1)
        if _mmjob["running"] or _mmauto["running"]:
            raise CliError("小地图索引正在构建，等它完成", 1)
        _job.update(id=_job["id"] + 1, running=True, log=[], done=0, total=1,
                    error="", stage="检查数据")
    CN_NX.mkdir(parents=True, exist_ok=True)

    def work() -> None:
        log = lambda s: _job["log"].append(s)     # noqa: E731
        try:
            need = [n for n, p in (("String.nx", CN_NX / "String.nx"),
                                   ("Map.nx", CN_NX / "Map.nx"),
                                   ("Mob.nx", CN_NX / "Mob.nx"),
                                   ("Npc.nx", CN_NX / "Npc.nx"),
                                   ("Character.nx", CN_NX / "Character.nx"),
                                   ("Skill.nx", CN_NX / "Skill.nx")) if not p.exists()]
            if need:
                _job.update(stage="转换", done=0, total=len(need))
                log("转换缺失数据：" + "、".join(need))
                c_convert_cn(log)
                _job["done"] = len(need)
            else:
                log(".cache\\cn 的 .nx 都在，跳过转换，直接重建小地图库")
            # 玩家外观池跟着「重新转换」一起强制重建（人物素材可能刚重转过）
            if _ppool_available():
                log("重建玩家外观池（YOLO 导出加速用）…")
                try:
                    _player_pool_build(log=log, force=True)
                except Exception as exc:       # noqa: BLE001 - 不阻断后续建库
                    log(f"玩家外观池失败：{exc}（导出仍可跑，会慢些）")
            # Map.nx 换过/等级表没生成时顺手补齐；已有同源缓存则不重复全库扫
            if (_nx_dir() / "Map.nx").exists() and not _map_info_ready():
                try:
                    _map_info_table(log=log)
                except Exception as exc:       # noqa: BLE001 - 不阻断后续建库
                    log(f"现代地图等级表失败：{exc}（列表仍可用，只是部分图没等级）")
            # 强制重建：删掉三处戳，让 mini-all / 兜底 / 签名都重跑
            for name in ("index.meta.json", "auto.meta.json", "thumbs.npz"):
                f = MMIDX / name
                if f.exists():
                    f.unlink()
            _job.update(stage="小地图索引", done=0, total=0)
            log("重建全库小地图索引（mini-all，约 1.4 万张）…")
            _minimap_build()
            if _mmjob["error"]:
                raise RuntimeError(_mmjob["error"])
            _job.update(stage="兜底小地图", done=0, total=1)
            log("生成退化 canvas 的兜底小地图 …")
            _minimap_fallback_build()
            _job.update(stage="", done=1, total=1)
            log("重新转换完成 ✔（小地图库 + 找图索引已就绪）")
        except Exception as exc:               # noqa: BLE001
            _job["error"] = str(exc)
            _job["log"].append(f"出错：{exc}")
        finally:
            _job["running"] = False
            _lists.clear()

    threading.Thread(target=work, daemon=True).start()
    return {"started": True, "job": _job["id"]}


def _port_busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.6)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _is_wztool(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ui", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def cmd_web(args) -> int:
    port = args.port
    if not 1 <= port <= 65535:
        raise CliError(f"端口号必须在 1~65535：{port}", 1)

    # 已经有 wztool 在跑：直接复用（双击第二次不会出现两个服务抢一个端口）
    if _port_busy(port) and _is_wztool(port):
        url = f"http://127.0.0.1:{port}/"
        print(f"已有 wztool 服务在跑：{url} —— 直接打开页面，不再起第二个进程。")
        if not args.no_open:
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception:
                pass
        return 0

    # 端口可能被别的程序占用，也可能被 Windows/Hyper-V 保留。
    # 前者 connect_ex 能发现，后者只有 bind 才会报 WinError 10013，
    # 所以统一以实际 bind 结果为准，失败就顺延找下一个可用端口。
    srv = None
    last_error = None
    for candidate in range(port, min(65536, port + 500)):
        # 直接 bind。系统保留端口上 connect_ex 会等 0.6 秒超时，
        # 先探测再把这类端口扫一遍会让启动卡住一分多钟。
        try:
            srv = _Server(("127.0.0.1", candidate), _Handler)
        except OSError as e:
            last_error = e
            continue
        port = candidate
        break

    if srv is None:
        detail = f"：{last_error}" if last_error else ""
        raise CliError(f"端口 {args.port} 起不来{detail}；试试 wztool web --port 9000", 1)

    if port != args.port:
        print(f"端口 {args.port} 不可用，自动改用 {port}")
    url = f"http://127.0.0.1:{port}/"
    print(f"wztool web 已启动: {url}  （CLI 版页面；Ctrl+C 退出）")
    # 启动即预热小地图库（找图用）：用户点「找图」时一般已经建好，
    # 不用干等一分钟；延迟几秒让地图列表/接口先响应。
    minimap_warmup(delay=3.0)
    if not args.no_open:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    return 0


# ---------------------------------------------------------------- 子命令实现

def _log_print(s: str) -> None:
    print(s, flush=True)


def cmd_state(a) -> int:
    _out(c_state(), a.json)
    return 0


def cmd_browse(a) -> int:
    _out(c_browse(a.path), a.json)
    return 0


def cmd_workspace(a) -> int:
    _out(c_workspace(a.path), a.json)
    return 0


def cmd_convert(a) -> int:
    d = c_convert(a.files, a.force, _log_print)
    _out(d, a.json)
    return 0


def cmd_job(a) -> int:
    _out(c_job(), a.json)
    return 0


def cmd_mobs(a) -> int:
    d = c_mobs()
    if a.json or not a.filter:
        _out(d, a.json)
        return 0
    items = d["mobs"]
    if a.filter == "boss":
        items = [m for m in items if m["tier"] in ("boss", "big")]
    elif a.filter == "big":
        items = [m for m in items if m["tier"] == "big"]
    if a.name:
        print("id,name,tier,level,hp,boss,link,frames")
        for m in items:
            print(f"{m['id']},{m['name']},{m['tier']},{m['level']},{m['hp']},{m['boss']},{m['link']},{m['frames']}")
    else:
        for m in items:
            print(f"{m['id']}\t{m['name']}\t{m['tier']}\tLv{m['level']}\tHP {m['hp']}")
    print(f"# 共 {len(items)} 只", file=sys.stderr)
    return 0


def cmd_mob_maps(a) -> int:
    _out(c_mob_maps(a.id), a.json)
    return 0


def cmd_maps(a) -> int:
    d = c_maps()
    if a.json or not a.filter:
        _out(d, a.json)
        return 0
    ids = d["maps"]
    life = set(d["life_maps"])
    if a.filter == "mob":
        ids = [i for i in ids if i in life]
    elif a.filter == "empty":
        ids = [i for i in ids if i not in life]
    for i in ids:
        print(i)
    print(f"# 共 {len(ids)} 张（{len(life)} 张有怪）", file=sys.stderr)
    return 0


def cmd_map_info(a) -> int:
    d = c_map_info(a.id)
    if a.json:
        _out(d, a.json)
        return 0
    link = f"（链接图 → 目标 {d['link']['to']}）" if d.get("link") else ""
    b, w = d["bounds"], d["world"]
    print(f"地图 {d['id']}: 内容 {b['w']:.0f}×{b['h']:.0f} @ ({b['x']:.0f},{b['y']:.0f})"
          f" · 可导窗口 {w['w']:.0f}×{w['h']:.0f} @ ({w['x']:.0f},{w['y']:.0f}){link}")
    print(f"预览: {d['preview_px']['w']}×{d['preview_px']['h']} px"
          f"（缩放 {d['scale']:.3f}）· 刷怪 {d['life_count']} · "
          f"地面 {d['footholds']} 段 · 绳梯 {d['ladders']} 段")
    return 0


def cmd_mob_icon(a) -> int:
    _out(c_mob_icon(a.id), a.json)
    return 0


def cmd_mob_export(a) -> int:
    d = c_mob_export(a.id, preview=a.preview)
    if a.json:
        _out(d, True)
    else:
        link = f"（链接怪 → 画面同 {d['link']['to']}）" if d.get("link") else ""
        print(f"已导出 {d['count']} 帧 → {d['dir']} {link}")
    return 0


def cmd_pet_list(a) -> int:
    _out(c_pet_list(), a.json)
    return 0


def cmd_pet_export(a) -> int:
    d = c_pet_export(only=a.only, icons_only=a.icons_only, no_icons=a.no_icons,
                     stand_only=a.stand_only, first_frame=a.first_frame,
                     flat=a.flat, named=not a.unnamed)
    if a.json:
        _out(d, True)
    else:
        print(f"已导出 {d['count']} 张宠物图 → {d['dir']}")
    return 0

def cmd_mob_features(a) -> int:
    d = c_mob_features()
    _out(d, a.json)
    return 0


def cmd_char_parts(a) -> int:
    _out(c_char_parts(a.cat), a.json)
    return 0


def cmd_char_export(a) -> int:
    spec = {k: getattr(a, k) for k in CHAR_SLOTS if getattr(a, k, None)}
    spec["skin"] = a.skin
    spec["actions"] = [x for x in (a.actions or "stand1,walk1").split(",") if x]
    if a.parts:
        d = c_char_parts_sheet(spec)
    elif a.sheet:
        d = c_char_sheet(spec)
    else:
        d = c_char_export(spec)
    if a.json:
        _out(d, True)
    else:
        if a.parts:
            print(f"已导出 {len(d['slots'])} 个部件 → {d['dir']}（cell="
                  f"{d['cell'][0]}x{d['cell'][1]}，{len(d['actions'])} 动作 × {d['cols']} 帧网格）")
        else:
            print(f"已导出 {d['count']} 帧 → {d['dir']}"
                  + (f"（sprite sheet：{d['sheet_cells']} 格 → {d['sheet']}）" if a.sheet else ""))
    return 0


def cmd_mob_frames(a) -> int:
    """列出一只怪有哪些动画（stand/move/jump/hit/die1…）与帧数。"""
    d = c_mob_export(a.id, preview=True)
    anims: dict[str, int] = {}
    for f in d.get("frames", []):
        anims[f["anim"]] = max(anims.get(f["anim"], 0), f["frame"] + 1)
    data = {"id": a.id, "dir": d["dir"], "total_frames": d["count"],
            "link": d.get("link"), "anims": anims}
    _out(data, a.json)
    return 0


def cmd_map_export(a) -> int:
    view = None
    if getattr(a, "view", None):
        try:
            parts = [float(v) for v in str(a.view).replace("，", ",").split(",")]
            if len(parts) != 2:
                raise ValueError
            view = tuple(parts)
        except ValueError:
            print("错误: --view 应为 X,Y（导出窗口左上角世界坐标，如 850,-900）",
                  file=sys.stderr)
            return 2
    d = c_map_export(a.id, preview=a.preview, mobs=a.mobs, density=a.density,
                     view=view, seed=getattr(a, "seed", None),
                     no_bg=bool(getattr(a, "no_bg", False)),
                     drops=bool(getattr(a, "drops", False)),
                     players=bool(getattr(a, "players", False)))
    if a.json:
        _out(d, True)
    else:
        link = f"（链接图 → 画面同 {d['link']['to']}）" if d.get("link") else ""
        p = d["preview"]
        mobs = " · 已合成怪物" if d.get("mobs") else ""
        win = d.get("window")
        where = f" · 窗口 ({win['x']},{win['y']})" if win else " · 整图 1:1"
        print(f"地图 {a.id}: {p['w']}×{p['h']}{where} · 刷怪 {d['life_count']} · "
              f"地面 {d['footholds']} 段 · 绳梯 {d['ladders']} 段{mobs} {link}")
        print(f"目录: {d['dir']}")
        print(f"预览: {d['preview_path']}")
    return 0


def cmd_map_all(a) -> int:
    d = c_map_all(a.workers, log=print)
    if a.json:
        _out(d, True)
    else:
        if not d.get("started"):
            print(f"全库 {d['total']} 张都已出过图，无需重跑（清缓存或删 .build/mapall 可强制）")
        else:
            print(f"全库出图完成: 可显示 {d['ok']}/{d['total']} · 失败 {d['fail']} · "
                  f"耗时 {d['elapsed_min']} 分钟；缓存目录 .cache\\map\\<id>")
    return 0


def cmd_clear_cache(a) -> int:
    _out(c_clear_cache(), a.json)
    return 0


def cmd_cls_build(a) -> int:
    _cls_assets_build(log=None if a.json else print)
    if _assetsjob.get("error"):
        raise CliError(str(_assetsjob["error"]), 1)
    _cls_icons_build(log=None if a.json else print)
    if _iconsjob.get("error"):
        raise CliError(str(_iconsjob["error"]), 1)
    _cls_frame_cache_build(log=None if a.json else print)
    if _framejob.get("error"):
        raise CliError(str(_framejob["error"]), 1)
    _out(_cls_assets_state(), a.json)
    return 0


def cmd_cls_assets(a) -> int:
    d = _cls_assets_state()
    if a.json:
        _out(d, True)
        return 0
    print(f"怀旧服素材目录: {'就绪' if d['ready'] else '未就绪'} · "
          f"{d['count']} 个素材 / {d['frames']} 帧")
    for cat, label in (("character", "人物"), ("mob", "怪物"),
                       ("pet", "宠物"), ("skill", "技能"),
                       ("effect", "特效")):
        x = d["categories"].get(cat) or {}
        print(f"  {label:4s} {x.get('count', 0):5d} 个 · {x.get('frames', 0):7d} 帧")
    return 0


def cmd_cls_list(a) -> int:
    d = c_cls_assets(a.cat, a.group or "", a.q or "")
    if a.json:
        _out(d, True)
        return 0
    items = d.get("items") or []
    for row in items[:200]:
        print(f"{row.get('group', '-'):10s} {row.get('id', ''):12s} "
              f"{row.get('name', '')}  ({row.get('frames', 0)} 帧)")
    print(f"# 共 {d.get('count', 0)} 个", file=sys.stderr)
    return 0


def cmd_cls_export(a) -> int:
    cat = _cls_cat(a.cat)
    if a.all:
        catalog = _cls_asset_catalog()
        groups = ((catalog.get("assets") or {}).get(cat) or {})
        if a.group:
            groups = {a.group: groups.get(a.group) or {}}
        files = 0
        assets = 0
        for gname, items in groups.items():
            for ident in items:
                r = _cls_export_one(cat, gname, ident, layer=a.layer or "", bulk=True)
                files += int(r.get("count") or 0)
                assets += 1
        d = {"category": cat, "assets": assets, "count": files, "dir": str(EXPORTS)}
        if a.json:
            _out(d, True)
        else:
            print(f"已导出怀旧服 {cat}：{assets} 个素材 / {files} 帧 → {EXPORTS}")
        return 0
    if not a.id:
        raise CliError("缺少素材 id（或用 --all 导出该类别全部）", 2)
    d = c_cls_asset_export(cat, a.group or "", a.id, a.layer or "")
    if a.json:
        _out(d, True)
    else:
        print(f"已导出 {d['count']} 帧 → {d['dir']}")
    return 0


# ---------------------------------------------------------------- 参数与入口

def _j(p: argparse.ArgumentParser):
    p.add_argument("--json", action="store_true", help="输出完整 JSON（机器可读；默认是人类摘要）")


def build_parser() -> argparse.ArgumentParser:
    epilog = """\
典型调用流程（AI/程序视角）:
  1. wztool state --json                      # 看有没有设置工作区
  2. wztool workspace "D:/path/to/nxrun"       # 设置工作区（放 .wz/.nx 的目录）
  3. wztool convert Mob.wz Map.wz String.wz    # wz → nx（需要 bin\\ 里的原生工具）
  4. wztool mobs --json                        # 怪物列表（图鉴/素材浏览）
  5. wztool mob-export 0100100                 # → .exports/mobs/0100100/（逐帧 PNG + manifest.csv）
  6. wztool maps --json                        # 地图列表（含 life_maps=有怪的图）
  7. wztool map-info 000050000 --json          # 地图元信息（不渲染，含可导窗口范围）
  8. wztool map-export 000050000 --mobs        # → .exports/maps/000050000/（map.json + 贴图 + 窗口图）
  9. wztool map-minimap 000050000              # → 游戏内小地图 PNG
  10. wztool map-pathdata 102000000 --cls      # → 寻路数据包（小地图 + 拼接全图 + 地形/绳梯标注）

约定:
  - 所有 id 兼容带/不带前导 0（"0100100" 与 "100100" 等价）。
  - 链接图/链接怪（WZ info/link 机制）自动顺链解析，返回 JSON 里有 link 字段。
  - 怪物帧 PNG 的 ox/oy 是锚点（脚底中心）；map.json 的 life[].cy 是怪站的地面 y。
  - --json 永远输出完整数据；不加 --json 时列表类命令只打摘要/表头，省 token。
"""
    ap = argparse.ArgumentParser(
        prog="wztool",
        description="WzToolkit CLI —— 冒险岛 .wz 资源导入/转换/浏览/导出（供人类与 AI/程序调用）",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", metavar="<command>")

    p = sub.add_parser("state", help="查看当前状态（工作区 / 工具是否就绪 / 导出目录）")
    _j(p); p.set_defaults(fn=cmd_state)

    p = sub.add_parser("workspace", help="设置工作区（放 .wz/.nx 的目录，或国服客户端目录）",
                       epilog="示例: wztool workspace D:/MapleStory/nxrun\n"
                              "      wztool workspace \"C:/Program Files/上海数龙科技有限公司/冒险岛online/mxdclassic\"  # 国服数据源")
    p.add_argument("path", help="目录绝对路径")
    _j(p); p.set_defaults(fn=cmd_workspace)

    p = sub.add_parser("browse", help="列出目录内容（path 省略 = 磁盘根）")
    p.add_argument("path", nargs="?", default="")
    _j(p); p.set_defaults(fn=cmd_browse)

    p = sub.add_parser("convert", help="把 .wz 转成 .nx（国服模式=全量转换到 .cache\\cn）",
                       epilog="示例: wztool convert Mob.wz Map.wz --force")
    p.add_argument("files", nargs="*", default=[], help=".wz 文件名（相对工作区；国服模式忽略）")
    p.add_argument("--force", action="store_true", help="已转过的也重转")
    _j(p); p.set_defaults(fn=cmd_convert)

    p = sub.add_parser("job", help="查询后台任务进度（web 模式下 convert 用）")
    _j(p); p.set_defaults(fn=cmd_job)

    p = sub.add_parser("mobs", help="列出全部怪物（tier=big/boss/normal，含等级血量）",
                       epilog="不加 --json 时只打印表格式列表；--name 加中文名列。")
    p.add_argument("--filter", choices=["all", "boss", "big"], default="",
                   help="按档位筛：boss=BOSS+大BOSS，big=只看大BOSS")
    p.add_argument("--name", action="store_true", help="非 JSON 输出带名字列")
    _j(p); p.set_defaults(fn=cmd_mobs)

    p = sub.add_parser("mob-maps", help="这只怪自然刷新在哪些地图（life 反向聚合）")
    p.add_argument("id", help="怪 id（带不带前导 0 都行）")
    _j(p); p.set_defaults(fn=cmd_mob_maps)

    p = sub.add_parser("maps", help="列出全部地图 id（life_maps=有怪自然刷新的图）")
    p.add_argument("--filter", choices=["all", "mob", "empty"], default="",
                   help="mob=只看有怪的图，empty=只看无怪图")
    _j(p); p.set_defaults(fn=cmd_maps)

    p = sub.add_parser("map-info", help="查地图元信息（不渲染：尺寸/世界坐标/刷怪统计）",
                       epilog="比 map-export 快一个量级（只解析 map.json，不出图）。\n"
                              "bounds=内容包围盒；world=加 40px pad 的世界范围（导出窗口就在这里走）。\n"
                              "导出图固定 1366×768（客户端画面），--view 选窗口位置。")
    p.add_argument("id", help="9 位地图 id（链接图自动转向目标图）")
    _j(p); p.set_defaults(fn=cmd_map_info)

    p = sub.add_parser("char-parts", help="某个部位的人物素材列表（skin/hair/face/cap/coat/…）",
                       epilog="配合 char-export 拼一套选装；id 都是 8 位（如 00030000）。")
    p.add_argument("cat", nargs="?", default="hair",
                   help="部位：" + "/".join(CHAR_CATS) + "（默认 hair）")
    _j(p); p.set_defaults(fn=cmd_char_parts)

    p = sub.add_parser("char-export", help="按选装导出人物动画帧 PNG（默认 stand1+walk1）",
                       epilog="例：wztool char-export --hair 00030000 --face 00020000 "
                              "--coat 01040000 --pants 01060000 --shoes 01070000\n"
                              "输出 .exports/chars/<slug>/：逐帧 PNG + manifest.csv + look.json")
    p.add_argument("--skin", type=int, default=0, help="肤色编号（0=Light，见 char-parts skin）")
    for _s in CHAR_SLOTS:
        p.add_argument(f"--{_s}", default="", metavar="ID", help=f"{_s} 素材 id")
    p.add_argument("--actions", default="stand1,walk1", help="逗号分隔的动作名")
    p.add_argument("--sheet", action="store_true",
                   help="额外把全部帧拼成一张大图：sheet.png（每动作一行）+ sheet.json（每格坐标/锚点/延迟）")
    p.add_argument("--parts", action="store_true",
                   help="身体部件分开导出：parts/<部件>.png（每部件一张 sheet，与 full.png 同网格可逐层叠回）+ parts.json")
    _j(p); p.set_defaults(fn=cmd_char_export)

    p = sub.add_parser("mob-frames", help="列出一只怪的动画列表与帧数（stand/move/die1…）")
    p.add_argument("id", help="怪 id")
    _j(p); p.set_defaults(fn=cmd_mob_frames)

    p = sub.add_parser("mob-export", help="导出一只怪的全部动画帧 PNG + manifest.csv",
                       epilog="输出: .exports/mobs/<id>/（--preview 时进 .cache/mob/<id>/）。\n"
                              "manifest.csv 列: mob,anim,frame,file,w,h,ox,oy,delay；\n"
                              "ox/oy=锚点(脚底中心)，把各帧对到同一画布用它。")
    p.add_argument("id", help="怪 id（链接怪自动转向目标怪）")
    p.add_argument("--preview", action="store_true", help="只出预览缓存，不进 .exports")
    _j(p); p.set_defaults(fn=cmd_mob_export)

    p = sub.add_parser("pet-list", help="列出全部宠物（id / 名字 / 动作数 / 帧数）")
    _j(p); p.set_defaults(fn=cmd_pet_list)

    p = sub.add_parser("pet-export",
                       help="导出全部宠物图（逐帧 PNG + manifest.csv）",
                       epilog="默认输出 .exports/pets/<id>/；不带 --only 时导出所有宠物。\n"
                              "manifest.csv 列: id,name,anim,frame,file,w,h,ox,oy,delay。\n"
                              "全部导出约 12 万张 PNG，可用 --icons-only/--stand-only/--only 缩小范围。")
    p.add_argument("--only", default="", help="只导出这一只宠物（id）")
    p.add_argument("--icons-only", action="store_true", help="只导出 info/icon* 图标")
    p.add_argument("--no-icons", action="store_true", help="跳过 info/icon* 图标")
    p.add_argument("--stand-only", action="store_true", help="只导出 stand/stand0/stand1/stand2")
    p.add_argument("--first-frame", action="store_true", help="每个动作只导出第一帧")
    p.add_argument("--flat", action="store_true", help="不按宠物分目录，全部平铺到输出根目录")
    p.add_argument("--unnamed", action="store_true", help="目录名只用 id，不加中文名")
    _j(p); p.set_defaults(fn=cmd_pet_export)
    p = sub.add_parser("mob-icon", help="取一只怪的 stand 帧（路径/尺寸/锚点）",
                       epilog="给刷怪点叠怪、做图鉴头像用；ox/oy=脚底中心锚点。")
    p.add_argument("id", help="怪 id")
    _j(p); p.set_defaults(fn=cmd_mob_icon)

    p = sub.add_parser("mob-features",
                       help="全库怪物特征导出：每只怪每个动作每帧算特征向量（正向+镜像）",
                       epilog="输出: .exports/mob_features/（features.npy + metadata.jsonl + manifest.json）。\n"
                              "metadata.jsonl 的 index 对应 features.npy 的行号，按行做最近邻即可。\n"
                              "每只怪每个动作每帧一条（正向+镜像各一条），metadata 里 action/frame/flip 区分。")
    _j(p); p.set_defaults(fn=cmd_mob_features)

    p = sub.add_parser("cls-build", help="构建怀旧服人物/怪物/宠物/技能/特效素材目录")
    _j(p); p.set_defaults(fn=cmd_cls_build)

    p = sub.add_parser("cls-assets", help="查看怀旧服素材目录状态与各类数量")
    _j(p); p.set_defaults(fn=cmd_cls_assets)

    p = sub.add_parser("cls-list", help="列出怀旧服某类素材（character/mob/pet/skill/effect）")
    p.add_argument("cat", help="素材类别")
    p.add_argument("--group", default="", help="人物部位或技能职业卷等分组")
    p.add_argument("--q", default="", help="按 id / 中文名过滤")
    _j(p); p.set_defaults(fn=cmd_cls_list)

    p = sub.add_parser("cls-export", help="导出怀旧服素材逐帧 PNG + manifest")
    p.add_argument("cat", help="素材类别")
    p.add_argument("id", nargs="?", default="", help="素材 id（--all 时可省略）")
    p.add_argument("--group", default="", help="人物部位或技能职业卷等分组")
    p.add_argument("--layer", default="", help="技能只导出某图层（如 target）")
    p.add_argument("--all", action="store_true", help="导出该类别（或指定 group）全部素材")
    _j(p); p.set_defaults(fn=cmd_cls_export)

    p = sub.add_parser("map-export", help="导出一张地图（map.json + 贴图 + 渲染预览图）",
                       epilog="输出: .exports/maps/<id>/（--preview 时进 .cache/map/<id>/）。\n"
                              "map.json: life(刷怪表)/foothold(地面)/ladderRope(绳梯)/portal。\n"
                              "--mobs: 预览图直接把怪随机画上去（preview_mobs.png）。\n"
                              "--json 里的 life_points+overlay 可在任何客户端复现刷怪点。")
    p.add_argument("id", help="9 位地图 id（链接图自动转向目标图）")
    p.add_argument("--preview", action="store_true", help="只出预览缓存，不进 .exports")
    p.add_argument("--mobs", action="store_true",
                   help="预览图合成怪物（沿地面随机散布、贴地不悬空；动作状态也随机：站/走/攻击/受击/死亡等，"
                        "默认每次随机，--seed 可复现；大 BOSS 一律不合成）")
    p.add_argument("--drops", action="store_true",
                   help="再撒一层掉落物（preview_drops.png）：只掉本图怪的掉落表里的东西、"
                        "掉落点跟刷怪点走；金币 4 档 + chance 加权道具（掉落表来自服务端）")
    p.add_argument("--players", action="store_true",
                   help="再合入 1~5 个随机玩家（preview_players.png）：随机肤色/发型/脸型/装备"
                        "+随机名字，沿 foothold 贴地、50% 随机朝向；名字画进图（--seed 可复现）")
    p.add_argument("--seed", metavar="S", help="配合 --mobs：固定随机种子（同 seed 同布局；缺省每次随机）")
    p.add_argument("--density", type=int, default=1, metavar="N",
                   help="配合 --mobs：怪物密度倍数（1-10，默认 1；每个刷怪点放 N 只，左右散开）")
    p.add_argument("--no-bg", action="store_true",
                   help="不画背景（天幕/云/山等 back 层全跳过，画布透明），只出地形+建筑+物件；"
                        "输出 window_nobg.png")
    p.add_argument("--view", metavar="X,Y",
                   help="导出窗口左上角的世界坐标（默认地图正中）。导出图固定 1366×768 —— "
                        "和客户端画面同尺寸，只此一种；含负数时必须用 = 形式，如 --view=-1500,300")
    _j(p); p.set_defaults(fn=cmd_map_export)

    p = sub.add_parser("map-all",
                       help="全库出图：批量建好所有地图的预览缓存（之后浏览任何图都秒开）",
                       epilog="与 WebUI「预览」同一条链路（nxmap → map.json+贴图 → preview.png），\n"
                              "跑完等于把全库「能否正常显示」也验了一遍。断点续跑：\n"
                              "已完成记录在 .build/mapall/results.jsonl，中断后重跑自动跳过。\n"
                              "工作区第一次「转换」时也会自动跑这一步（进度在转换任务里显示）。\n"
                              "workers 默认 2：8 个会抢 23G Map.nx 和 CPU，网页浏览新图会卡几分钟。")
    p.add_argument("--workers", type=int, default=2, metavar="N",
                   help="并发进程数（默认 2；浏览无感，8 个抢资源）")
    _j(p); p.set_defaults(fn=cmd_map_all)

    p = sub.add_parser("map-minimap",
                       help="渲染游戏内小地图（miniMap canvas + 标记）→ PNG",
                       epilog="与客户端 UIMiniMap 同款算法：WZ 预烘焙的 miniMap/canvas\n"
                              "按 2^mag 换算坐标，叠上传送门(蓝圈)/NPC(黄点)/刷怪点(红橙品红)。\n"
                              "数据走 map-export 缓存（.cache/map/<id>/），二次调用秒回。")
    p.add_argument("id", help="9 位地图 id（链接图自动转向目标图）")
    p.add_argument("--zoom", type=int, default=2, metavar="N",
                   help="canvas 放大倍数（1-8，默认 2；1x=WZ 原始尺寸）")
    p.add_argument("--out", default="", metavar="PATH", help="输出 PNG 路径（默认 .exports/maps/<id>/minimap.png）")
    p.add_argument("--preview", action="store_true", help="数据只进预览缓存，不落 .exports")
    _j(p); p.set_defaults(fn=cmd_map_minimap)

    p = sub.add_parser("map-pathdata",
                       help="导出寻路数据包（真实 NPC/传送门大地图 + 带标记小地图/遮罩 + 地形/绳梯/传送门/NPC 标注）",
                       epilog="→ .exports/pathdata/mod|cls/<id>/：fullmap.png（透明底整图 1:1，"
                              "含真实 NPC 立绘/传送门素材）/ minimap.png（小地图含同款标记）/\n"
                              "minimap_mask.png（白=静态地形）/ annotations.json。\n"
                              "annotations.json 里每类标注同时给 world / fullmap_px / "
                              "minimap_px 三套坐标\n"
                              "+ 换算公式；foothold 带 id/prev/next/layer 拓扑，供游戏内识别地形\n"
                              "与绳子后做自动寻路。")
    p.add_argument("id", help="地图 id（怀旧服加 --cls，用不带前导零的页名）")
    p.add_argument("--cls", action="store_true",
                   help="数据走怀旧服 WZJS 大图库（默认现代 NX 库）")
    p.add_argument("--out", default="", metavar="DIR",
                   help="输出目录（默认 .exports/pathdata/mod|cls/<id>/）")
    _j(p); p.set_defaults(fn=cmd_map_pathdata)

    p = sub.add_parser("clear-cache", help="清空 .cache 预览缓存（.exports 不动）")
    _j(p); p.set_defaults(fn=cmd_clear_cache)

    p = sub.add_parser("web", help="启动本地 Web 页面（浏览器界面，人看；程序调用请用上面的子命令）",
                       epilog="页面与 CLI 共用同一套导出逻辑；端口默认 8000。")
    p.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.set_defaults(fn=cmd_web)

    return ap


def main(argv: list[str] | None = None) -> int:
    # stdout 重定向/管道时 Windows 默认用本地 GBK，怪名里有韩文等字符会直接
    # UnicodeEncodeError 崩掉——统一改成 UTF-8（批量脚本都按 UTF-8 解码）
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.encoding and stream.encoding.lower().replace("-", "") != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = build_parser()
    # 不带任何参数 = 双击 wztool.exe 的场景：直接启动 Web 页面（等效 wztool web）
    if not argv and len(sys.argv) == 1:
        args = ap.parse_args(["web"])
    else:
        args = ap.parse_args(argv)
    if not getattr(args, "cmd", None):
        ap.print_help()
        return 0
    try:
        return args.fn(args)
    except CliError as e:
        print(f"错误: {e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        print("\n中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
