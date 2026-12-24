"""悬浮球美术资源:把角色立绘做成圆形描画帧 + 毛玻璃盘。

纯 Pillow 实现:
- 圆形裁切(4x 超采样抗锯齿遮罩,边缘平滑)
- 多档缩放帧:静止时在头两帧轻推呼吸,悬停时向脸部推近(参考设计图二)
- 毛玻璃盘:半透明白 + 暖橙描边,四档透明度,悬停淡出时逐档切换

性能要点:
- 裁方与预缩放只在加载时做一次,得到 ``MASTER_SCALE`` 倍超采样的方形母版;
  每帧只从母版中央按 zoom 取景,单次 LANCZOS 缩到目标尺寸。
- 4x 超采样圆遮罩只生成一次;毛玻璃盘的高分辨率覆盖蒙版只绘制/降采样一次,
  四档渐隐只在最终尺寸上做合成。
- 所有 Pillow 运算先完成,最后统一创建 ``ImageTk.PhotoImage``。
- 结果按 (size, 资源绝对路径, mtime_ns, 文件大小, Tk 解释器) 做 LRU 缓存,
  重复尺寸调用直接返回同一组可复用的 PhotoImage 对象。
- 资源路径兼容 PyInstaller 的 ``sys._MEIPASS``,也兼容包内/项目根两种布局。
"""

from __future__ import annotations

import itertools
import math
import os
import stat
import sys
import threading
import weakref
from collections import OrderedDict

from PIL import Image, ImageChops, ImageDraw

try:  # 无显示/无 tkinter 的环境下仍可导入模块,build() 安全返回空
    import tkinter
    from PIL import ImageTk
except Exception:  # pragma: no cover - 仅无 Tk 环境走到
    tkinter = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]


# 与旧版 ballart.py 保持一致的美术参数
ZOOMS = (1.0, 1.05, 1.11, 1.18, 1.26, 1.35, 1.45, 1.55)
GLASS_ALPHAS = (110, 72, 38, 10)
GLASS_OUTLINE_COLOR = (255, 187, 120)
GLASS_OUTLINE_ALPHA = 230
DEFAULT_FACE_FILE = "assets/ball_face.png"

SS = 4  # 圆遮罩/毛玻璃盘的超采样倍数(每次构建只用一次)
MASTER_SCALE = 2  # 方形母版相对目标尺寸的超采样倍数
DEFAULT_CACHE_SIZE = 8  # 默认 LRU 容量(不同尺寸/资源各占一项)

# 通过环境变量覆盖缓存容量;非法值回退默认值
_cache_env = os.environ.get("PURIFY_BALLART_CACHE_SIZE", "").strip()
try:
    CACHE_MAXSIZE = max(1, int(_cache_env)) if _cache_env else DEFAULT_CACHE_SIZE
except ValueError:
    CACHE_MAXSIZE = DEFAULT_CACHE_SIZE


def resource_path(rel):
    """把资源相对路径解析为真实路径。

    查找顺序: PyInstaller ``sys._MEIPASS`` → 项目根目录(本包目录的上一级,
    与旧版根目录 ``ballart.py`` 的基准目录一致) → 包目录 → 当前工作目录。
    绝对路径原样返回;全部候选都不存在时返回第一个候选路径,交给调用方报错。
    """
    rel = os.fspath(rel)
    if os.path.isabs(rel):
        return rel

    bases = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bases.append(os.fspath(meipass))
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    bases.append(os.path.dirname(pkg_dir))
    bases.append(pkg_dir)
    bases.append(os.getcwd())

    seen = set()
    first = None
    for base in bases:
        key = os.path.normcase(base)
        if key in seen:
            continue
        seen.add(key)
        candidate = os.path.join(base, rel)
        if first is None:
            first = candidate
        if os.path.isfile(candidate):
            return candidate
    return first if first is not None else rel


# 保留旧私有名,便于复用旧内部调用
_resource_path = resource_path


def _stat_face(face_file):
    """定位立绘并取 mtime/size;缺失、目录或非法路径返回 None。"""
    try:
        path = resource_path(face_file)
        if not path:
            return None
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return os.path.abspath(path), st.st_mtime_ns, st.st_size


# ---------------------------------------------------------------------------
# Tk 解释器身份:root 销毁重建后,旧 PhotoImage 不能复用,缓存键要随之变化
# ---------------------------------------------------------------------------
_TK_TOKENS: "weakref.WeakKeyDictionary[object, tuple]" = weakref.WeakKeyDictionary()
_TK_TOKEN_SEQ = itertools.count(1)


def _current_tk_token():
    """返回当前默认 Tk root 的身份标记;无可用 root 时返回 None。"""
    if tkinter is None or ImageTk is None:
        return None
    root = getattr(tkinter, "_default_root", None)
    if root is None:
        return None
    try:
        token = _TK_TOKENS.get(root)
        if token is None:
            token = ("root", next(_TK_TOKEN_SEQ))
            _TK_TOKENS[root] = token
        return token
    except TypeError:  # 极少数不可弱引用的替代 root
        return ("id", id(root))


# ---------------------------------------------------------------------------
# LRU 缓存与统计
# ---------------------------------------------------------------------------
_LOCK = threading.RLock()
_CACHE: "OrderedDict[tuple, tuple[list, list]]" = OrderedDict()
_STATS = {
    "hits": 0,
    "misses": 0,
    "builds": 0,
    "evictions": 0,
    "errors": 0,
}


def _evict_locked():
    maxsize = max(1, int(CACHE_MAXSIZE))
    while len(_CACHE) > maxsize:
        _CACHE.popitem(last=False)
        _STATS["evictions"] += 1


def clear_cache():
    """清空 LRU 缓存并重置统计;下一次 build() 会重新生成全部帧。"""
    with _LOCK:
        _CACHE.clear()
        for name in _STATS:
            _STATS[name] = 0


def cache_stats():
    """返回缓存与构建统计快照。

    hits: 命中缓存的调用数;misses: 未命中(含失败)的调用数;
    builds: 成功生成并写入缓存的次数;evictions: LRU 淘汰数;
    errors: 资源缺失、解码/绘图或 Tk 创建失败次数;
    entries / maxsize: 当前缓存条目数与容量。
    """
    with _LOCK:
        snapshot = dict(_STATS)
        snapshot["entries"] = len(_CACHE)
        snapshot["maxsize"] = max(1, int(CACHE_MAXSIZE))
        return snapshot


# ---------------------------------------------------------------------------
# Pillow 渲染管线(全部在创建 PhotoImage 之前完成)
# ---------------------------------------------------------------------------
def _load_master(path, master_size):
    """读取立绘 → 居中裁方 → 单次缩放到方形母版(只做一次)。"""
    with Image.open(path) as im:
        im.load()
        if im.mode != "RGB":
            im = im.convert("RGB")
        width, height = im.size
        side = min(width, height)
        if side < 1:
            raise ValueError("face image is empty")
        if width != height:
            left = (width - side) // 2
            top = (height - side) // 2
            im = im.crop((left, top, left + side, top + side))
        # 大图降采样先做整数倍 area reduce(只做一次),再 LANCZOS 微调到母版尺寸;
        # 比直接 LANCZOS 整幅大图快数倍,肉眼看不出差别。
        factor = side // master_size
        if factor >= 2:
            im = im.reduce(factor)
            if im.width == master_size and im.height == master_size:
                return im
        return im.resize((master_size, master_size), Image.LANCZOS)


def _downsample_mask(mask, size):
    """把 size*SS 的超采样蒙版按面积平均降采样到目标尺寸,抗锯齿只做一次。"""
    if mask.width == size * SS and mask.height == size * SS:
        return mask.reduce(SS)
    return mask.resize((size, size), Image.LANCZOS)


def _circle_mask(size):
    """4x 超采样抗锯齿圆形遮罩(每次构建只生成一次)。"""
    hi = size * SS
    mask = Image.new("L", (hi, hi), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, hi - 1, hi - 1), fill=255)
    return _downsample_mask(mask, size)


def _render_art_frames(size, master, mask):
    """从母版中央按 zoom 取景,单次 LANCZOS 缩到目标尺寸并套圆形遮罩。"""
    master_side = master.width
    center = master_side / 2.0
    frames = []
    for zoom in ZOOMS:
        half = master_side / (2.0 * zoom)
        box = (center - half, center - half, center + half, center + half)
        frame = master.resize((size, size), Image.LANCZOS, box=box)
        frame.putalpha(mask)  # RGB → RGBA,alpha 即圆遮罩
        frames.append(frame)
    return frames


def _render_glass_frames(size):
    """毛玻璃盘:高分辨率覆盖蒙版只画/缩一次,四档渐隐在最终尺寸合成。"""
    hi = size * SS
    box = [
        int(hi * 0.09),
        int(hi * 0.07),
        int(hi * 0.91),
        int(hi * 0.94),
    ]
    radius = int(hi * 0.28)
    outline_width = 2 * SS

    fill_hi = Image.new("L", (hi, hi), 0)
    ImageDraw.Draw(fill_hi).rounded_rectangle(
        box, radius=radius, fill=255
    )
    outline_hi = Image.new("L", (hi, hi), 0)
    ImageDraw.Draw(outline_hi).rounded_rectangle(
        box, radius=radius, outline=255, width=outline_width
    )
    fill_cov = _downsample_mask(fill_hi, size)
    outline_cov = _downsample_mask(outline_hi, size)

    # 描边透明度固定(与旧版一致),只依赖覆盖度
    outline_alpha = ImageChops.multiply(
        outline_cov, Image.new("L", (size, size), GLASS_OUTLINE_ALPHA)
    )
    outline_layer = Image.new("RGBA", (size, size), (*GLASS_OUTLINE_COLOR, 0))
    outline_layer.putalpha(outline_alpha)

    frames = []
    for alpha in GLASS_ALPHAS:
        fill_alpha = ImageChops.multiply(
            fill_cov, Image.new("L", (size, size), alpha)
        )
        frame = Image.new("RGBA", (size, size), (255, 255, 255, 0))
        frame.putalpha(fill_alpha)
        frame.alpha_composite(outline_layer)
        frames.append(frame)
    return frames


def _render_pil(size, path):
    """一次构建的全部 Pillow 图像: (art_frames, glass_frames),均为 RGBA。"""
    max_zoom = max(ZOOMS)
    master_size = max(MASTER_SCALE * size, int(math.ceil(size * max_zoom)))
    master = _load_master(path, master_size)
    mask = _circle_mask(size)
    art_frames = _render_art_frames(size, master, mask)
    glass_frames = _render_glass_frames(size)
    return art_frames, glass_frames


# ---------------------------------------------------------------------------
# 公共 API
# ---------------------------------------------------------------------------
def build(size, face_file=DEFAULT_FACE_FILE):
    """返回 ``(art_frames, glass_frames)``;立绘缺失或环境不可用时返回 ``([], [])``。

    ``size`` 为目标边长(像素)。``art_frames`` 至少 8 帧(静止 → 推近),
    ``glass_frames`` 至少 4 帧(渐隐),元素均为 ``ImageTk.PhotoImage``。
    PhotoImage 需要在主线程已创建 Tk root 后创建。相同 (size, 资源路径, mtime)
    且 Tk 解释器未变时命中 LRU 缓存,返回同一组可复用的对象。
    """
    try:
        size = int(size)
    except (TypeError, ValueError, OverflowError):
        with _LOCK:
            _STATS["misses"] += 1
            _STATS["errors"] += 1
        return [], []
    if size <= 0:
        with _LOCK:
            _STATS["misses"] += 1
            _STATS["errors"] += 1
        return [], []

    with _LOCK:
        info = _stat_face(face_file)
        if info is None:
            _STATS["misses"] += 1
            _STATS["errors"] += 1
            return [], []
        path, mtime_ns, file_size = info

        token = _current_tk_token()
        if token is None:
            # 无 Tk root(如无显示环境/后台线程): 安全降级,不缓存失败结果
            _STATS["misses"] += 1
            _STATS["errors"] += 1
            return [], []

        key = (size, path, mtime_ns, file_size, token)
        cached = _CACHE.get(key)
        if cached is not None:
            _CACHE.move_to_end(key)
            _STATS["hits"] += 1
            return cached

        _STATS["misses"] += 1
        try:
            art_pil, glass_pil = _render_pil(size, path)
            art_frames = [ImageTk.PhotoImage(img) for img in art_pil]
            glass_frames = [ImageTk.PhotoImage(img) for img in glass_pil]
        except Exception:
            _STATS["errors"] += 1
            return [], []
        if not art_frames:
            _STATS["errors"] += 1
            return [], []

        result = (art_frames, glass_frames)
        _CACHE[key] = result
        _STATS["builds"] += 1
        _evict_locked()
        return result


__all__ = [
    "build",
    "clear_cache",
    "cache_stats",
    "resource_path",
    "ZOOMS",
    "GLASS_ALPHAS",
    "DEFAULT_FACE_FILE",
    "CACHE_MAXSIZE",
]
