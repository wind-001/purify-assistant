"""FloatingOrb：常驻悬浮球视觉原语。

性能约定
--------
* 不使用常驻 ``after`` 呼吸定时器：静止态零重绘。
* 鼠标进入/离开只驱动一个 spring；同一时刻最多一个调度任务。
* 进入时先同步应用第一帧反馈（ring + 预渲染帧），随后才由 60fps 调度接管。
* 数据刷新只改 3 个文本项，不重建 Canvas。
"""

from __future__ import annotations

import tkinter as tk
from typing import Callable

from .. import ballart
from ..motion import IMMEDIATE_RESPONSE, MotionScheduler, SpringValue
from ..theme import Palette
from ..typography import OrbFonts
from .draw import draw_round_rect


# 数据盘(标题/百分比/内存/胶囊/胶囊文字)共用 tag:每帧移动/显隐只发一次
# Tcl 调用,避免逐项循环把主线程繁忙时的动效帧时间放大数倍。
_OVERLAY_TAG = "orb_overlay"


class FloatingOrb(tk.Canvas):
    """角色立绘悬浮球：悬停推近、数据盘淡出、按压反馈、拖动光标。"""

    LABEL = "天天开心!!!"

    def __init__(
        self,
        master: tk.Misc,
        *,
        scheduler: MotionScheduler,
        palette: Palette,
        fonts: OrbFonts,
        size: int,
        visual_scale: float = 1.0,
        reduced_motion: bool = False,
        art_builder: Callable[[int], tuple[list, list]] | None = None,
        on_hover_changed: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(
            master,
            width=size,
            height=size,
            bg=palette.transparent,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            takefocus=1,
        )
        self._scheduler = scheduler
        self._palette = palette
        self._fonts = fonts
        self._size = int(size)
        self._scale = max(0.5, float(visual_scale))
        self._reduced = reduced_motion or scheduler.reduced_motion
        self._art_builder = art_builder or (lambda s: ballart.build(s))
        self._on_hover_changed = on_hover_changed

        # 0..1 的归一化量：0.004 / 0.08 的阈值让视觉到位后立即停表（约 200ms）。
        self._hover_spring = SpringValue(
            0.0, "snappy", rest_value=0.004, rest_velocity=0.08
        )
        self._hover_handle = None
        self._hover_target = 0.0
        self._presence = 0.0
        self._press = 0.0
        self._art_index = -1
        self._glass_index = -1
        self._overlay_hidden: bool | None = None
        self._ring_visible: bool | None = None
        self._ring_pressed: bool | None = None
        self._slide = 0.0
        self._art: list = []
        self._glass: list = []
        self._panel_ids: list[int] = []
        self._pct_text = "--"
        self._mem_text = "扫描中"

        self._build()
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")

    # -- 只读属性（同时便于测试）------------------------------------------
    @property
    def size(self) -> int:
        return self._size

    @property
    def presence(self) -> float:
        return self._presence

    @property
    def press(self) -> float:
        return self._press

    # -- 构建 -------------------------------------------------------------
    def _build(self) -> None:
        self.delete("all")
        self._slide = 0.0
        self._art_index = -1
        self._glass_index = -1
        self._overlay_hidden = None
        self._ring_visible = None
        self._ring_pressed = None
        self._panel_ids = []
        size = self._size
        palette = self._palette
        s = self._scale
        c = size / 2.0

        try:
            self._art, self._glass = self._art_builder(size)
        except Exception:
            self._art, self._glass = [], []

        if self._art:
            self._art_id = self.create_image(c, c, image=self._art[0], anchor="center")
            if self._glass:
                self._glass_id = self.create_image(c, c, image=self._glass[0], anchor="center")
            else:
                self._glass_id = None
        else:
            pad = 4 * s
            self.create_oval(pad, pad, size - pad, size - pad,
                             fill=palette.ball_fallback, outline=palette.ball_outline,
                             width=max(1, int(round(2 * s))))
            self._art_id = None
            self._glass_id = None

        # 悬停环：在预渲染帧尚未切出时也提供“即时响应”。
        inset = max(1.0, 1.5 * s)
        self._ring_id = self.create_oval(
            inset, inset, size - inset, size - inset,
            outline=palette.accent,
            width=max(2, int(round(2 * s))),
            state="hidden",
        )

        f = self._fonts
        th = f.title.metrics("linespace")
        ph = f.pct.metrics("linespace")
        mh = f.mem.metrics("linespace")
        gap1 = max(1.0, 2 * s)
        gap2 = max(2.0, 4 * s)
        gap3 = max(3.0, 6 * s)
        pill_pad_y = 4 * s
        pill_h = mh + pill_pad_y * 2
        total = th + gap1 + ph + gap2 + mh + gap3 + pill_h
        top = max(4 * s, (size - total) / 2.0)
        y_title = top + th / 2.0
        y_pct = top + th + gap1 + ph / 2.0
        y_mem = top + th + gap1 + ph + gap2 + mh / 2.0
        y_pill = y_mem + mh / 2.0 + gap3 + pill_h / 2.0
        self._slide_max = size * 0.26

        # 有立绘/玻璃盘时用原深色文字；缺图兜底是深色椭圆，改用高对比浅色文字。
        title_fill = palette.ball_title if self._art else palette.toast_fg
        text_fill = palette.ball_text if self._art else palette.toast_fg
        mem_fill = palette.ball_dim if self._art else palette.toast_fg
        title_id = self.create_text(
            c, y_title, text="加速球", fill=title_fill, font=f.title,
            tags=_OVERLAY_TAG,
        )
        pct_id = self.create_text(
            c, y_pct, text=self._pct_text, fill=text_fill, font=f.pct,
            tags=_OVERLAY_TAG,
        )
        mem_id = self.create_text(
            c, y_mem, text=self._mem_text, fill=mem_fill, font=f.mem,
            tags=_OVERLAY_TAG,
        )
        pw = min(f.mem.measure(self.LABEL) + 16 * s, size * 0.86)
        pw = max(pw, 24 * s)
        pill_id = draw_round_rect(
            self,
            c - pw / 2.0,
            y_pill - pill_h / 2.0,
            c + pw / 2.0,
            y_pill + pill_h / 2.0,
            pill_h / 2.0,
            fill=palette.pill_bg,
            outline=palette.pill_outline,
            width=max(1, int(round(s))),
            tags=_OVERLAY_TAG,
        )
        pill_text_id = self.create_text(
            c, y_pill, text=self.LABEL, fill=palette.pill_text, font=f.mem,
            tags=_OVERLAY_TAG,
        )
        self._title_id = title_id
        self._pct_id = pct_id
        self._mem_id = mem_id
        self._pill_id = pill_id
        self._pill_text_id = pill_text_id
        self._panel_ids = [title_id, pct_id, mem_id, pill_id, pill_text_id]
        self._overlay_state = None
        self._apply_presence(self._presence, force=True)

    # -- 外显更新 ---------------------------------------------------------
    def set_data(self, pct_text: str, mem_text: str) -> None:
        """只更新变化的文本项；等宽数字避免左右跳动。"""
        if pct_text != self._pct_text:
            self._pct_text = pct_text
            self.itemconfigure(self._pct_id, text=pct_text)
        if mem_text != self._mem_text:
            self._mem_text = mem_text
            self.itemconfigure(self._mem_id, text=mem_text)

    def set_press(self, value: float) -> None:
        value = max(0.0, min(1.0, float(value)))
        if abs(value - self._press) < 0.0005:
            return
        self._press = value
        self._apply_presence(self._presence)

    # -- 悬停 -------------------------------------------------------------
    def _on_enter(self, _event=None) -> None:
        self._set_hover(True)
        if self._on_hover_changed is not None:
            self._on_hover_changed(True)

    def _on_leave(self, _event=None) -> None:
        self._set_hover(False)
        if self._on_hover_changed is not None:
            self._on_hover_changed(False)

    def _set_hover(self, hovered: bool) -> None:
        target = 1.0 if hovered else 0.0
        self._hover_target = target
        self._hover_spring.set_target(target)
        if self._hover_handle is not None:
            self._hover_handle.cancel()
            self._hover_handle = None
        if self._reduced:
            self._hover_spring.snap()
            self._apply_presence(self._hover_spring.value, force=True)
            return
        # 即时响应：进入时先把弹簧从 0 抬到一个非零视觉步进，并立刻应用，
        # 下一帧从该位置继续，因此不会出现先动后回退的抖动。
        if target > 0 and self._hover_spring.value < IMMEDIATE_RESPONSE:
            self._hover_spring.value = IMMEDIATE_RESPONSE
            self._hover_spring.velocity = 0.0
            self._apply_presence(self._hover_spring.value, force=True)
        if self._hover_spring.settled:
            self._apply_presence(self._hover_spring.value)
            return
        self._hover_handle = self._scheduler.track(
            self._hover_spring,
            self._apply_presence,
            on_done=self._on_hover_done,
        )

    def _on_hover_done(self) -> None:
        # 自然收敛后释放句柄,避免长期持有一个已完成的 MotionHandle
        self._hover_handle = None

    # -- 帧应用 -----------------------------------------------------------
    def _apply_presence(self, value: float, force: bool = False) -> None:
        value = max(0.0, min(1.0, float(value)))
        # 防止调度器在取消后残留回调把状态往回拉
        if not force and abs(value - self._hover_spring.value) > 0.25:
            value = self._hover_spring.value
        self._presence = value
        palette = self._palette
        s = self._scale

        combined = min(1.0, value + self._press * 0.18)
        if self._art:
            idx = int(round(combined * (len(self._art) - 1)))
            if force or idx != self._art_index:
                self._art_index = idx
                self.itemconfigure(self._art_id, image=self._art[idx])
        if self._art and self._glass:
            gi = int(round(min(1.0, value) * (len(self._glass) - 1)))
            hide_glass = value > 0.90
            if force or hide_glass != (self._glass_index == -1) or (
                not hide_glass and gi != self._glass_index
            ):
                self._glass_index = -1 if hide_glass else gi
                if hide_glass:
                    self.itemconfigure(self._glass_id, state="hidden")
                else:
                    self.itemconfigure(
                        self._glass_id, state="normal", image=self._glass[gi]
                    )

        slide = value * self._slide_max
        dy = slide - self._slide
        if abs(dy) > 0.01:
            self.move(_OVERLAY_TAG, 0, dy)
            self._slide = slide
        hidden = value > 0.76
        if force or hidden != self._overlay_state:
            self._overlay_state = hidden
            self.itemconfigure(
                _OVERLAY_TAG, state="hidden" if hidden else "normal"
            )

        pressed = self._press > 0.08
        ring_visible = value > 0.005 or self._press > 0.01
        if (
            force
            or ring_visible != self._ring_visible
            or (ring_visible and pressed != self._ring_pressed)
        ):
            self._ring_visible = ring_visible
            self._ring_pressed = pressed if ring_visible else None
            if ring_visible:
                self.itemconfigure(
                    self._ring_id,
                    state="normal",
                    outline=palette.accent_pressed if pressed else palette.accent,
                    width=max(2, int(round((2.6 if pressed else 2.0) * s))),
                )
            else:
                self.itemconfigure(self._ring_id, state="hidden")

    # -- 清理 -------------------------------------------------------------
    def stop(self) -> None:
        if self._hover_handle is not None:
            self._hover_handle.cancel()
            self._hover_handle = None

    def destroy(self) -> None:
        self.stop()
        super().destroy()
