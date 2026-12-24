"""按压反馈、状态徽标、Tooltip 与 Toast。"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from typing import Callable, Sequence

from ..motion import (
    EFFECTS,
    IMMEDIATE_RESPONSE,
    TIMING,
    MotionScheduler,
    SpringValue,
)
from .draw import draw_round_rect


class PressFeedback:
    """把按下/抬起映射为 0..1 的 snappy spring，可被快速连点打断。"""

    def __init__(
        self,
        scheduler: MotionScheduler,
        on_change: Callable[[float], None],
        *,
        reduced_motion: bool = False,
        spec: str = "snappy",
    ) -> None:
        self._scheduler = scheduler
        self._on_change = on_change
        self._spring = SpringValue(0.0, spec)
        self._handle = None
        self._reduced = reduced_motion or scheduler.reduced_motion

    @property
    def value(self) -> float:
        return self._spring.value

    def press(self) -> None:
        self._animate(1.0)

    def release(self) -> None:
        self._animate(0.0)

    def cancel(self) -> None:
        self._animate(0.0)

    def stop(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _animate(self, target: float) -> None:
        self._spring.set_target(target)
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self._reduced:
            self._spring.snap()
            self._on_change(self._spring.value)
            return
        # 按下时先同步给出一小步可见反馈，再交给调度器；与悬停的即时响应一致。
        if target > 0 and self._spring.value < IMMEDIATE_RESPONSE:
            self._spring.value = IMMEDIATE_RESPONSE
            self._spring.velocity = 0.0
            self._on_change(self._spring.value)
        if self._spring.settled:
            self._on_change(self._spring.value)
            return
        self._handle = self._scheduler.track(
            self._spring, lambda value: self._on_change(value)
        )


class StatusBadge(tk.Frame):
    """小圆点 + 文本，用于操作/系统状态反馈。"""

    _TONES = ("neutral", "accent", "success", "warning", "danger")

    def __init__(
        self,
        master: tk.Misc,
        *,
        palette,
        font,
        scale: float = 1.0,
        text: str = "",
        tone: str = "neutral",
        bg: str | None = None,
    ) -> None:
        super().__init__(master, bg=bg or palette.surface, highlightthickness=0, bd=0)
        self._palette = palette
        self._bg = bg or palette.surface
        dot = max(8, int(round(8 * scale)))
        self._dot = tk.Canvas(
            self, width=dot, height=dot, bg=self._bg, highlightthickness=0, bd=0
        )
        self._dot.pack(side="left", padx=(0, max(4, int(round(6 * scale)))))
        self._dot_id = self._dot.create_oval(1, 1, dot - 1, dot - 1, outline="", fill=palette.text_dim)
        self._label = tk.Label(
            self,
            text="",
            bg=self._bg,
            fg=palette.text_dim,
            font=font,
            anchor="w",
            justify="left",
            padx=0,
            pady=0,
        )
        self._label.pack(side="left", fill="x", expand=True)
        self.set(text, tone)

    def set(self, text: str, tone: str = "neutral") -> None:
        if tone not in self._TONES:
            tone = "neutral"
        colors = {
            "neutral": self._palette.text_dim,
            "accent": self._palette.accent,
            "success": self._palette.success,
            "warning": self._palette.warning,
            "danger": self._palette.danger,
        }
        color = colors[tone]
        self._dot.itemconfigure(self._dot_id, fill=color)
        text_color = self._palette.text_dim if tone == "neutral" else color
        if self._label.cget("text") != text:
            self._label.configure(text=text)
        self._label.configure(fg=text_color)


def _make_non_activating(window: tk.Misc) -> None:
    """Windows：给浮层加 WS_EX_NOACTIVATE，避免提示抢焦点导致球/面板收起。"""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        GWL_EXSTYLE = -20
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080
        hwnds = {int(window.winfo_id())}
        try:
            parent = int(user32.GetParent(hwnds.copy().pop()))
            if parent:
                hwnds.add(parent)
        except Exception:
            pass
        for hwnd in hwnds:
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
    except Exception:
        pass


class _Bubble(tk.Toplevel):
    """无边框、不抢焦点、自动淡入淡出的轻量气泡基类。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        scheduler: MotionScheduler,
        palette,
        font,
        scale: float,
        monitors: Callable[[], Sequence] | None = None,
        fade_in: str = "fast",
        hold_ms: int = TIMING["tooltip_hold"],
        reduced_motion: bool = False,
    ) -> None:
        super().__init__(master)
        self.withdraw()
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-transparentcolor", palette.transparent)
        except tk.TclError:
            pass
        self.configure(bg=palette.transparent, highlightthickness=0)
        self._scheduler = scheduler
        self._palette = palette
        self._font = font
        self._scale = scale
        self._monitors = monitors
        self._fade_in = fade_in
        self._hold_ms = hold_ms
        self._reduced = reduced_motion or scheduler.reduced_motion
        self._canvas = tk.Canvas(
            self, bg=palette.transparent, highlightthickness=0, bd=0
        )
        self._canvas.pack()
        self._handle = None
        self._hold_job = None
        self._visible = False
        self._alpha = 0.0
        self._size = (0, 0)
        self._text = ""

    @property
    def is_visible(self) -> bool:
        return self._visible

    @property
    def bubble_size(self) -> tuple[int, int]:
        return self._size

    def _render(self, text: str) -> tuple[int, int]:
        dpi = self._scale
        pad_x = int(round(12 * dpi))
        pad_y = int(round(7 * dpi))
        linespace = self._font.metrics("linespace")
        width = self._font.measure(text) + pad_x * 2
        height = linespace + pad_y * 2
        self._canvas.delete("all")
        self._canvas.configure(width=width, height=height)
        draw_round_rect(
            self._canvas,
            1,
            1,
            width - 1,
            height - 1,
            int(round(10 * dpi)),
            fill=self._palette.toast_bg,
            outline=self._palette.border,
            width=1,
        )
        self._canvas.create_text(
            width / 2, height / 2, text=text, fill=self._palette.toast_fg, font=self._font
        )
        self._size = (width, height)
        self._text = text
        return self._size

    def _clamped_xy(self, center_x: int, anchor_y: int, placement: str) -> tuple[int, int]:
        w, h = self._size
        gap = int(round(10 * self._scale))
        x = int(round(center_x - w / 2))
        monitors = list(self._monitors()) if self._monitors else []
        if monitors:
            monitor = None
            for m in monitors:
                if m.left <= center_x <= m.right and m.top <= anchor_y <= m.bottom:
                    monitor = m
                    break
            if monitor is None:
                monitor = min(
                    monitors,
                    key=lambda m: min(abs(center_x - m.left), abs(center_x - m.right))
                    + min(abs(anchor_y - m.top), abs(anchor_y - m.bottom)),
                )
            margin = int(round(8 * self._scale))
            left = monitor.left + margin
            right = monitor.right - w - margin
            top = monitor.top + margin
            bottom = monitor.bottom - h - margin
        else:
            limit_w = self.winfo_screenwidth()
            limit_h = self.winfo_screenheight()
            left, right, top, bottom = 8, limit_w - w - 8, 8, limit_h - h - 8

        above = int(round(anchor_y - h - gap))
        below = int(round(anchor_y + gap))
        if placement == "above":
            # 球靠近屏幕顶部时自动翻到下方，避免提示遮住球或贴边裁切。
            y = above if above >= top else below
        else:
            y = below if below <= bottom else above
        x = max(left, min(x, right))
        y = max(top, min(y, bottom))
        return x, y

    def _set_alpha(self, alpha: float) -> None:
        self._alpha = max(0.0, min(1.0, float(alpha)))
        try:
            self.attributes("-alpha", self._alpha)
        except tk.TclError:
            pass

    def show(self, text: str, center_x: int, anchor_y: int, *, placement: str = "above") -> None:
        """在锚点上方/下方显示气泡；重复调用会重置停留计时。"""
        self._cancel_motion()
        self._cancel_hold()
        if not self._visible or text != self._text:
            self._render(text)
        x, y = self._clamped_xy(center_x, anchor_y, placement)
        self.geometry(f"{self._size[0]}x{self._size[1]}+{x}+{y}")
        if not self._visible:
            self._set_alpha(0.0)
            # 首次映射前先加 NOACTIVATE，避免提示浮现时抢走焦点/打断面板交互。
            _make_non_activating(self)
            self.deiconify()
            self.lift()
            _make_non_activating(self)
        self._visible = True
        if self._reduced:
            self._set_alpha(1.0)
        else:
            start = self._alpha
            effect = EFFECTS[self._fade_in]
            self._handle = self._scheduler.play(
                effect, lambda e: self._set_alpha(start + (1.0 - start) * e)
            )
        self._hold_job = self.after(self._hold_ms, self.hide)

    def hide(self) -> None:
        self._cancel_hold()
        self._cancel_motion()
        if not self._visible:
            return
        if self._reduced:
            self._finish_hide()
            return
        start = self._alpha
        self._handle = self._scheduler.play(
            EFFECTS["micro"],
            lambda e: self._set_alpha(start * (1.0 - e)),
            on_done=self._finish_hide,
        )

    def _finish_hide(self) -> None:
        self._handle = None
        self._visible = False
        self._set_alpha(0.0)
        try:
            self.withdraw()
        except tk.TclError:
            pass

    def _cancel_motion(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _cancel_hold(self) -> None:
        if self._hold_job is not None:
            try:
                self.after_cancel(self._hold_job)
            except tk.TclError:
                pass
            self._hold_job = None

    def destroy(self) -> None:
        self._cancel_hold()
        self._cancel_motion()
        super().destroy()


class Tooltip(_Bubble):
    """悬浮说明气泡：延迟出现由调用方负责，本类只管展示与淡入淡出。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        scheduler: MotionScheduler,
        palette,
        font,
        scale: float,
        monitors: Callable[[], Sequence] | None = None,
        reduced_motion: bool = False,
    ) -> None:
        super().__init__(
            master,
            scheduler=scheduler,
            palette=palette,
            font=font,
            scale=scale,
            monitors=monitors,
            fade_in="tooltip",
            hold_ms=TIMING["tooltip_hold"],
            reduced_motion=reduced_motion,
        )


class Toast(_Bubble):
    """轻提示：用于缩放确认、操作结果等瞬时反馈。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        scheduler: MotionScheduler,
        palette,
        font,
        scale: float,
        monitors: Callable[[], Sequence] | None = None,
        reduced_motion: bool = False,
    ) -> None:
        super().__init__(
            master,
            scheduler=scheduler,
            palette=palette,
            font=font,
            scale=scale,
            monitors=monitors,
            fade_in="toast",
            hold_ms=TIMING["toast_hold"],
            reduced_motion=reduced_motion,
        )
