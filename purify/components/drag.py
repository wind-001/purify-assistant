"""拖拽吸附原语：1:1 跟手、rAF 合并、越界阻尼、速度驱动吸附。"""

from __future__ import annotations

import time
import tkinter as tk
from typing import Callable, Iterable

from ..geometry import Rect, VelocityTracker, drag_position, snap_position
from ..motion import EFFECTS, TIMING


class DragSnapController:
    """把 Tk 鼠标事件转换为窗口位置更新。

    * 拖拽过程中只在 after_idle 合并后的单次 flush 里移动窗口，不做状态重绘。
    * 松手用最近速度决定吸附方向，并以 snap 效果动画到目标。
    * 吸附动画中再次按下会立即取消吸附，从当前位置开始新的拖拽。
    """

    def __init__(
        self,
        root: tk.Misc,
        *,
        scheduler,
        move_to: Callable[[int, int], None],
        get_origin: Callable[[], tuple[int, int]],
        get_size: Callable[[], int],
        get_monitors: Callable[[], Iterable[Rect]],
        on_click: Callable[[], None] | None = None,
        on_state: Callable[[str], None] | None = None,
        on_settled: Callable[[int, int], None] | None = None,
        reduced_motion: bool = False,
        drag_threshold: float | None = None,
        resistance: float = 0.28,
        max_overshoot: float = 64.0,
        snap_margin: int = 16,
        fling_speed: float = 650.0,
        corner_zone: float = 96.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._root = root
        self._scheduler = scheduler
        self._move_to = move_to
        self._get_origin = get_origin
        self._get_size = get_size
        self._get_monitors = get_monitors
        self._on_click = on_click
        self._on_state = on_state
        self._on_settled = on_settled
        self._reduced = reduced_motion or scheduler.reduced_motion
        self._threshold = float(
            TIMING["drag_threshold"] if drag_threshold is None else drag_threshold
        )
        self._resistance = resistance
        self._max_overshoot = max_overshoot
        self._snap_margin = snap_margin
        self._fling_speed = fling_speed
        self._corner_zone = corner_zone
        self._clock = time.perf_counter if clock is None else clock
        self._tracker = VelocityTracker()

        self._state = "idle"
        self._pressed = False
        self._dragging = False
        self._pending: tuple[int, int, float] | None = None
        self._flush_scheduled = False
        self._origin = (0, 0)
        self._press_xy = (0, 0)
        self._last_xy: tuple[int, int] | None = None
        self._snap_handle = None

    # -- 只读状态 ---------------------------------------------------------
    @property
    def state(self) -> str:
        return self._state

    @property
    def is_dragging(self) -> bool:
        return self._dragging

    @property
    def is_snapping(self) -> bool:
        return self._state == "snapping"

    # -- 事件入口 ---------------------------------------------------------
    def press(self, event) -> None:
        """ButtonPress-1：中断吸附，记录抓取点，不做任何窗口移动。"""
        self._cancel_snap()
        origin = self._get_origin()
        self._origin = (int(origin[0]), int(origin[1]))
        self._press_xy = (int(event.x_root), int(event.y_root))
        self._last_xy = self._origin
        self._pressed = True
        self._dragging = False
        self._pending = None
        now = self._clock()
        self._tracker.reset()
        self._tracker.add(self._press_xy[0], self._press_xy[1], now)
        self._set_state("pressed")

    def motion(self, event) -> None:
        """B1-Motion：只记录最新指针样本，after_idle 时统一移动窗口。"""
        if not self._pressed:
            return
        self._pending = (int(event.x_root), int(event.y_root), self._clock())
        if not self._flush_scheduled:
            self._flush_scheduled = True
            try:
                self._root.after_idle(self._flush)
            except tk.TclError:
                self._flush_scheduled = False

    def _flush(self) -> None:
        self._flush_scheduled = False
        if not self._pressed or self._pending is None:
            return
        px, py, now = self._pending
        self._pending = None
        self._tracker.add(px, py, now)
        dx = px - self._press_xy[0]
        dy = py - self._press_xy[1]
        if not self._dragging:
            if abs(dx) + abs(dy) < self._threshold:
                return
            self._dragging = True
            self._set_state("dragging")
        target_x = self._origin[0] + dx
        target_y = self._origin[1] + dy
        size = int(self._get_size())
        monitors = list(self._get_monitors())
        x, y = drag_position(
            target_x,
            target_y,
            size,
            size,
            monitors,
            resistance=self._resistance,
            max_overshoot=self._max_overshoot,
        )
        self._last_xy = (x, y)
        self._move_to(x, y)

    def release(self, event) -> None:
        """ButtonRelease-1：未移动算点击；移动后按速度吸附。"""
        if not self._pressed:
            return
        self._pressed = False
        now = self._clock()
        px, py = int(event.x_root), int(event.y_root)
        self._pending = None
        if not self._dragging:
            self._tracker.reset()
            self._set_state("idle")
            if self._on_click is not None:
                self._on_click()
            return

        # 释放点可能还没被 after_idle flush 处理：用释放点补算一次最终位置。
        self._tracker.add(px, py, now)
        dx = px - self._press_xy[0]
        dy = py - self._press_xy[1]
        size = int(self._get_size())
        monitors = list(self._get_monitors())
        x, y = drag_position(
            self._origin[0] + dx,
            self._origin[1] + dy,
            size,
            size,
            monitors,
            resistance=self._resistance,
            max_overshoot=self._max_overshoot,
        )
        self._last_xy = (x, y)
        self._move_to(x, y)
        self._dragging = False
        if self._pending is not None:
            self._pending = None
        vx, vy = self._tracker.velocity()
        result = snap_position(
            x,
            y,
            size,
            size,
            monitors,
            velocity=(vx, vy),
            margin=self._snap_margin,
            fling_speed=self._fling_speed,
            corner_zone=self._corner_zone,
        )
        self._snap_to(result.x, result.y)

    # -- 吸附动画 ---------------------------------------------------------
    def _cancel_snap(self) -> None:
        if self._snap_handle is not None:
            self._snap_handle.cancel()
            self._snap_handle = None

    def _snap_to(self, target_x: int, target_y: int) -> None:
        self._cancel_snap()
        current_x, current_y = self._last_xy or self._get_origin()
        if self._reduced or (current_x == target_x and current_y == target_y):
            self._move_to(target_x, target_y)
            self._last_xy = (target_x, target_y)
            self._set_state("idle")
            if self._on_settled is not None:
                self._on_settled(target_x, target_y)
            return
        self._set_state("snapping")
        dx = float(target_x - current_x)
        dy = float(target_y - current_y)

        def on_frame(eased: float) -> None:
            x = int(round(current_x + dx * eased))
            y = int(round(current_y + dy * eased))
            if self._last_xy != (x, y):
                self._last_xy = (x, y)
                self._move_to(x, y)

        def on_done() -> None:
            self._snap_handle = None
            self._move_to(target_x, target_y)
            self._last_xy = (target_x, target_y)
            self._set_state("idle")
            if self._on_settled is not None:
                self._on_settled(target_x, target_y)

        self._snap_handle = self._scheduler.play(EFFECTS["snap"], on_frame, on_done=on_done)

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        if self._on_state is not None:
            self._on_state(state)

    def stop(self) -> None:
        self._cancel_snap()
        self._pending = None
        self._pressed = False
        self._dragging = False
        self._set_state("idle")

    # -- 测试辅助（无需真实 Tk 事件对象）---------------------------------
    def press_at(self, x_root: int, y_root: int) -> None:
        self.press(_Point(x_root, y_root))

    def motion_at(self, x_root: int, y_root: int) -> None:
        self.motion(_Point(x_root, y_root))

    def release_at(self, x_root: int, y_root: int) -> None:
        self.release(_Point(x_root, y_root))


class _Point:
    __slots__ = ("x_root", "y_root")

    def __init__(self, x_root: int, y_root: int) -> None:
        self.x_root = x_root
        self.y_root = y_root
