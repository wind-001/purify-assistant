"""面板 Morphing 控制：球 ↔ 面板的空间连续与可中断显隐。

窗口尺寸在面板生命周期内保持不变；动画只移动窗口位置（平台窗口级）
并调节窗口透明度，不逐帧 resize，也不重建面板内容。
"""

from __future__ import annotations

import tkinter as tk
from typing import Callable

from ..motion import MotionScheduler, SpringValue


class MorphingPanel:
    """驱动一个固定尺寸的 Toplevel 做可逆、可重定向的展开/收起。"""

    def __init__(
        self,
        window: tk.Toplevel,
        scheduler: MotionScheduler,
        *,
        reduced_motion: bool = False,
    ) -> None:
        self.window = window
        self._scheduler = scheduler
        self._reduced = reduced_motion or scheduler.reduced_motion
        # 位移用 standard，透明度用 snappy：位置和淡入淡出都可在中途反手。
        # 位置以像素计：收敛阈值 0.5px / 14px·s⁻¹，肉眼不可见即停止调度。
        self._x = SpringValue(0.0, "standard", rest_value=0.5, rest_velocity=14.0)
        self._y = SpringValue(0.0, "standard", rest_value=0.5, rest_velocity=14.0)
        self._opacity = SpringValue(
            0.0, "snappy", rest_value=0.003, rest_velocity=0.06
        )
        self._handles: dict[str, object] = {}
        self._want_open = False
        self._shown = False
        self._last_pos: tuple[int, int] | None = None
        self._last_alpha = -1.0
        self._on_open: Callable[[], None] | None = None
        self._open_notified = False

    @property
    def wants_open(self) -> bool:
        return self._want_open

    @property
    def is_visible(self) -> bool:
        return self._shown

    @property
    def opacity(self) -> float:
        return self._opacity.value

    def show(
        self,
        target_xy: tuple[int, int],
        origin_xy: tuple[int, int],
        *,
        on_open: Callable[[], None] | None = None,
    ) -> None:
        was_open = self._want_open
        self._want_open = True
        if not was_open:
            self._open_notified = False
        if on_open is not None:
            self._on_open = on_open
        tx, ty = int(round(target_xy[0])), int(round(target_xy[1]))
        ox, oy = int(round(origin_xy[0])), int(round(origin_xy[1]))
        if self._reduced:
            self._cancel_all()
            self._x.snap(tx)
            self._y.snap(ty)
            self._opacity.snap(1.0)
            if not self._shown:
                self._show_window()
                self._shown = True
            self._apply()
            self._notify_open()
            return

        if not self._shown:
            # 首次出现：从球旁边的锚点出发，初始透明；随后的弹簧驱动拼合。
            self._x.snap(ox)
            self._y.snap(oy)
            self._opacity.snap(0.0)
            self._last_pos = None
            self._last_alpha = -1.0
            self._apply()
            self._show_window()
            self._shown = True
        self._x.set_target(tx)
        self._y.set_target(ty)
        self._opacity.set_target(1.0)
        self._schedule()

    def hide(self, destination_xy: tuple[int, int] | None = None) -> None:
        self._want_open = False
        self._open_notified = False
        if not self._shown:
            return
        if destination_xy is not None:
            self._x.set_target(int(round(destination_xy[0])))
            self._y.set_target(int(round(destination_xy[1])))
        self._opacity.set_target(0.0)
        if self._reduced:
            self._cancel_all()
            self._x.snap()
            self._y.snap()
            self._opacity.snap()
            self._finish_hide()
            return
        self._schedule()
        if self._all_settled() and not self._want_open:
            self._finish_hide()

    def hide_now(self) -> None:
        """立即收起（拖拽开始、缩放重建等场景），不触发动画。"""
        self._want_open = False
        self._open_notified = False
        if not self._shown:
            return
        self._cancel_all()
        self._x.snap()
        self._y.snap()
        self._opacity.snap(0.0)
        self._finish_hide()

    def stop(self) -> None:
        """退出时立即停掉所有回调（不改变窗口显隐）。"""
        self._cancel_all()

    def _show_window(self) -> None:
        try:
            self._set_alpha(0.0)
            self.window.deiconify()
            self.window.lift()
        except tk.TclError:
            pass

    def _cancel_all(self) -> None:
        for handle in self._handles.values():
            try:
                handle.cancel()
            except Exception:
                pass
        self._handles.clear()

    def _schedule(self) -> None:
        self._cancel_all()
        for name, spring in (("x", self._x), ("y", self._y), ("opacity", self._opacity)):
            if spring.settled:
                continue
            self._handles[name] = self._scheduler.track(
                spring, lambda _value: self._apply()
            )
        self._apply()

    def _all_settled(self) -> bool:
        return self._x.settled and self._y.settled and self._opacity.settled

    def _set_alpha(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        try:
            self.window.attributes("-alpha", value)
        except tk.TclError:
            pass
        self._last_alpha = value

    def _apply(self) -> None:
        if not self._shown:
            return
        x = int(round(self._x.value))
        y = int(round(self._y.value))
        alpha = max(0.0, min(1.0, self._opacity.value))
        if self._last_pos != (x, y):
            try:
                self.window.geometry(f"+{x}+{y}")
            except tk.TclError:
                return
            self._last_pos = (x, y)
        if abs(alpha - self._last_alpha) > 0.002:
            self._set_alpha(alpha)
        if not self._want_open and self._opacity.settled:
            # 收起以透明度收敛为准，立即释放位移任务并 withdraw，避免透明窗残留拦截鼠标。
            self._finish_hide()
        elif self._want_open and self._opacity.settled and self._x.settled and self._y.settled:
            self._set_alpha(1.0)
            self._notify_open()

    def _finish_hide(self) -> None:
        if not self._shown:
            return
        self._cancel_all()
        self._opacity.snap(0.0)
        self._set_alpha(0.0)
        try:
            self.window.withdraw()
        except tk.TclError:
            pass
        self._shown = False
        self._last_pos = None

    def _notify_open(self) -> None:
        if self._open_notified:
            return
        self._open_notified = True
        callback = self._on_open
        if callback is not None:
            try:
                callback()
            except Exception:
                pass
