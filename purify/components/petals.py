"""氛围层：轻柔飘雪 + 少量梅瓣（古风看板背景）。

灵感来自 Antigravity 客户端那种克制的雪花漂浮感，但按宣纸底色重新配色：
暖白六出雪花带一点古籍压印般的暖灰投影，缓缓旋转飘落；偶尔一朵淡梅瓣
点缀“飞雪落梅”的意境。

约束：
* 只是 Canvas 上的非交互 item，不绑定事件、不拦截点击/拖拽；
* 只在面板打开时运行，收起/隐藏/销毁立即取消 after 定时器；
* 约 30fps（``TIMING["petal_tick"]``），每帧只更新十来个粒子；
* 减弱动态效果下保留静态飞雪/梅瓣；高对比度模式下完全不绘制。
"""

from __future__ import annotations

import math
import random
import time
import tkinter as tk

from ..motion import TIMING
from ..theme import (
    PETAL_COLORS,
    PETAL_COUNT,
    SNOW_COLORS,
    SNOW_COUNT,
    SNOW_SHADOW,
)
from ..theme import Palette


class PetalField:
    """一个 Canvas 上的飞雪 + 落花氛围层。"""

    # 梅瓣局部形状（归一化坐标，y 轴略压扁，柔和不规则）
    _PETAL_SHAPE = (
        (0.00, -1.00),
        (0.62, -0.48),
        (0.86, 0.18),
        (0.38, 0.86),
        (0.00, 1.00),
        (-0.38, 0.86),
        (-0.86, 0.18),
        (-0.62, -0.48),
    )

    def __init__(
        self,
        canvas: tk.Canvas,
        *,
        palette: Palette,
        dpi_scale: float = 1.0,
        reduced_motion: bool = False,
        high_contrast: bool = False,
    ) -> None:
        self._canvas = canvas
        self._palette = palette
        self._scale = max(0.5, float(dpi_scale))
        self._reduced = bool(reduced_motion)
        self._high_contrast = bool(high_contrast)
        self._items: list[int] = []
        self._particles: list[dict] = []
        self._timer = None
        self._running = False
        self._last = 0.0
        self._w = 1
        self._h = 1
        self._rng = random.Random(20261224)

    # -- 生命周期 ---------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._running

    @property
    def has_timer(self) -> bool:
        return self._timer is not None

    def spawn(self, width: int, height: int) -> None:
        """按画布尺寸重新布置雪花/梅瓣（列表重画时调用，位于行内容下层）。"""
        self._items = []
        self._particles = []
        if self._high_contrast:
            return
        w = max(40, int(width))
        h = max(40, int(height))
        self._w, self._h = w, h
        s = self._scale
        rng = self._rng
        snow_count = 6 if self._reduced else SNOW_COUNT
        petal_count = 1 if self._reduced else PETAL_COUNT
        for _ in range(snow_count):
            self._spawn_snow(w, h, s, rng)
        for _ in range(petal_count):
            self._spawn_petal(w, h, s, rng)
        if self._running and not self._reduced and self._items:
            self._last = time.perf_counter()
            self._ensure_timer()

    def _spawn_snow(self, w: int, h: int, s: float, rng: random.Random) -> None:
        radius = rng.uniform(3.0, 5.8) * s
        p = {
            "kind": "snow",
            "x": rng.uniform(0.0, w),
            "y": rng.uniform(0.0, h),
            "r": radius,
            "vy": rng.uniform(8.0, 17.0) * s,
            "amp": rng.uniform(6.0, 16.0) * s,
            "phase": rng.uniform(0.0, math.tau),
            "omega": rng.uniform(0.35, 0.8),
            "angle": rng.uniform(0.0, math.tau),
            "spin": rng.uniform(-0.55, 0.55),
            "color": rng.choice(SNOW_COLORS),
            "shadow": SNOW_SHADOW,
            "offset": max(0.8, 0.9 * s),
            "lines": [],
        }
        width_shadow = max(1, int(round(1.0 * s)))
        width_main = max(1, int(round(1.0 * s)))
        # 先画暖灰投影，再叠暖白雪花，让白雪在宣纸底上也有清晰而柔和的轮廓。
        for axis in range(3):
            coords = self._snow_axis_coords(p, axis, shadow=True)
            item = self._canvas.create_line(
                *coords,
                fill=p["shadow"],
                width=width_shadow,
                capstyle="round",
                tags=("ambient", "snow"),
            )
            p["lines"].append([axis, item, None])
        for axis in range(3):
            coords = self._snow_axis_coords(p, axis, shadow=False)
            item = self._canvas.create_line(
                *coords,
                fill=p["color"],
                width=width_main,
                capstyle="round",
                tags=("ambient", "snow"),
            )
            p["lines"][axis][2] = item
        self._particles.append(p)
        for entry in p["lines"]:
            self._items.append(entry[1])
            self._items.append(entry[2])

    def _spawn_petal(self, w: int, h: int, s: float, rng: random.Random) -> None:
        p = {
            "kind": "petal",
            "x": rng.uniform(0.0, w),
            "y": rng.uniform(0.0, h),
            "size": rng.uniform(4.2, 7.8) * s,
            "vy": rng.uniform(8.0, 18.0) * s,
            "amp": rng.uniform(7.0, 18.0) * s,
            "phase": rng.uniform(0.0, math.tau),
            "omega": rng.uniform(0.35, 0.85),
            "angle": rng.uniform(0.0, math.tau),
            "spin": rng.uniform(-0.85, 0.85),
            "color": rng.choice(PETAL_COLORS),
        }
        item = self._canvas.create_polygon(
            self._petal_coords(p),
            smooth=True,
            fill=p["color"],
            outline="",
            tags=("ambient", "petal"),
        )
        p["item"] = item
        self._particles.append(p)
        self._items.append(item)

    def start(self) -> None:
        """面板展开时调用；高对比度/减弱动态效果下安全空转。"""
        self._running = True
        if self._items and not self._reduced:
            self._last = time.perf_counter()
            self._ensure_timer()

    def stop(self) -> None:
        """面板收起/隐藏/销毁时调用；停止后不留下任何 after。"""
        self._running = False
        self._cancel_timer()

    def destroy(self) -> None:
        self.stop()
        self._items = []
        self._particles = []

    # -- 内部 -------------------------------------------------------------
    def _ensure_timer(self) -> None:
        if (
            self._timer is None
            and self._running
            and self._items
            and not self._reduced
            and not self._high_contrast
        ):
            try:
                self._timer = self._canvas.after(TIMING["petal_tick"], self._tick)
            except tk.TclError:
                self._timer = None

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            try:
                self._canvas.after_cancel(self._timer)
            except tk.TclError:
                pass
            self._timer = None

    def _petal_coords(self, p: dict) -> list[float]:
        ca = math.cos(p["angle"])
        sa = math.sin(p["angle"])
        size = p["size"]
        x0, y0 = p["x"], p["y"]
        out: list[float] = []
        for u, v in self._PETAL_SHAPE:
            px = u * size
            py = v * size * 0.62
            out.append(x0 + px * ca - py * sa)
            out.append(y0 + px * sa + py * ca)
        return out

    def _snow_axis_coords(self, p: dict, axis: int, *, shadow: bool) -> list[float]:
        theta = p["angle"] + axis * math.pi / 3.0
        dx = math.cos(theta) * p["r"]
        dy = math.sin(theta) * p["r"]
        off = p["offset"] if shadow else 0.0
        x, y = p["x"] + off, p["y"] + off
        return [x - dx, y - dy, x + dx, y + dy]

    def _tick(self) -> None:
        self._timer = None
        if not self._running or not self._items:
            return
        try:
            if not self._canvas.winfo_exists():
                return
        except tk.TclError:
            return
        now = time.perf_counter()
        dt = min(0.08, max(0.0, now - self._last))
        self._last = now
        w, h = self._w, self._h
        s = self._scale
        for p in self._particles:
            p["y"] += p["vy"] * dt
            p["phase"] += p["omega"] * dt
            p["x"] += math.cos(p["phase"]) * p["amp"] * dt
            p["angle"] += p["spin"] * dt
            if p["kind"] == "snow":
                radius = p["r"]
                if p["y"] - radius > h:
                    p["y"] = -radius - self._rng.uniform(0.0, 28.0) * s
                    p["x"] = self._rng.uniform(0.0, w)
                    p["phase"] = self._rng.uniform(0.0, math.tau)
                if p["x"] < -radius:
                    p["x"] = w + radius
                elif p["x"] > w + radius:
                    p["x"] = -radius
                try:
                    for axis, shadow_item, main_item in p["lines"]:
                        self._canvas.coords(
                            shadow_item, *self._snow_axis_coords(p, axis, shadow=True)
                        )
                        self._canvas.coords(
                            main_item, *self._snow_axis_coords(p, axis, shadow=False)
                        )
                except tk.TclError:
                    return
            else:
                size = p["size"]
                if p["y"] - size > h:
                    p["y"] = -size - self._rng.uniform(0.0, 36.0) * s
                    p["x"] = self._rng.uniform(0.0, w)
                    p["phase"] = self._rng.uniform(0.0, math.tau)
                if p["x"] < -size:
                    p["x"] = w + size
                elif p["x"] > w + size:
                    p["x"] = -size
                try:
                    self._canvas.coords(p["item"], *self._petal_coords(p))
                except tk.TclError:
                    return
        self._ensure_timer()
