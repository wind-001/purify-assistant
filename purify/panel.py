"""应用看板面板：常驻 Toplevel（隐藏时零重绘），组合交互原语。"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from typing import Callable, Iterable

from .components.draw import draw_round_rect
from .components.feedback import StatusBadge
from .components.morph import MorphingPanel
from .components.petals import PetalField
from .motion import TIMING, MotionScheduler
from .theme import (
    PANEL_H,
    PANEL_W,
    PANEL_PAD,
    PANEL_CORNER_R,
    ROW_RADIUS,
    MIN_PANEL_HEIGHT,
    Palette,
    scaled_size,
)
from .typography import FontSet


def _fit_text(text: str, font, max_px: int) -> str:
    """按像素宽度裁切并加省略号，防止长应用名/路径与右侧内存列重叠。"""
    if max_px <= 0:
        return ""
    if font.measure(text) <= max_px:
        return text
    ellipsis = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid] + ellipsis) <= max_px:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ellipsis if lo else ellipsis


def _mem_text(mb: float) -> str:
    return f"{mb:.0f} MB" if mb >= 1 else "<1 MB"


class PanelView(tk.Toplevel):
    """固定尺寸的展开面板；内容在隐藏时保留但从不被调度器重绘。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        scheduler: MotionScheduler,
        palette: Palette,
        fonts: FontSet,
        dpi_scale: float = 1.0,
        reduced_motion: bool = False,
        high_contrast: bool = False,
        autostart_enabled: bool = False,
        on_toggle_pid: Callable[[int], None],
        on_toggle_all: Callable[[list[int]], None],
        on_filter_changed: Callable[[str], None],
        on_kill: Callable[[], None],
        on_autostart: Callable[[bool], None],
        on_close: Callable[[], None],
        on_escape: Callable[[], None] | None = None,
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
        self._fonts = fonts
        self._dpi = max(0.5, float(dpi_scale))
        self._reduced = reduced_motion or scheduler.reduced_motion
        self._high_contrast = bool(high_contrast)
        self._on_toggle_pid = on_toggle_pid
        self._on_toggle_all = on_toggle_all
        self._on_filter_changed = on_filter_changed
        self._on_kill = on_kill
        self._on_autostart = on_autostart
        self._on_close = on_close
        self._on_escape = on_escape or on_close
        self._initial_autostart = bool(autostart_enabled)

        self.width_px = scaled_size(PANEL_W, self._dpi)
        self.height_px = scaled_size(PANEL_H, self._dpi)
        self.geometry(f"{self.width_px}x{self.height_px}")

        # 列表状态
        self._apps: list[dict] = []
        self._selected: set[int] = set()
        self._filter_text = ""
        self._visible: list[dict] = []
        self._order: list[int] = []
        self._row_items: dict[int, dict] = {}
        self._sel_snapshot: dict[int, bool] = {}
        self._mem_snapshot: dict[int, str] = {}
        self._sig_snapshot: dict[int, tuple] = {}
        self._hover_index: int | None = None
        self._kbd_index: int | None = None
        self._empty_id: int | None = None
        self._rendered_width = 0
        self._resize_job = None
        self._destroyed = False

        self._pad_top = self._p(6)
        self._row_gap = self._p(3)
        self._name_h = fonts.body_bold.metrics("linespace")
        self._sub_h = fonts.caption.metrics("linespace")
        self._row_h = max(
            self._p(44),
            self._pad_top + self._name_h + self._row_gap + self._sub_h + self._pad_top,
        )

        self._build_card()
        self._build_header()
        self._build_progress()
        self._build_controls()
        self._build_list()
        self._build_footer()

        self.morph = MorphingPanel(self, scheduler, reduced_motion=self._reduced)

        self.bind("<Escape>", lambda _e: self._on_escape())
        self.bind("<Control-f>", self._focus_search_event)
        try:
            self.bind_all("<MouseWheel>", self._on_wheel, add="+")
        except tk.TclError:
            pass

    # -- 尺寸工具 ---------------------------------------------------------
    def _p(self, px: float) -> int:
        return int(round(px * self._dpi))

    @property
    def wants_open(self) -> bool:
        return self.morph.wants_open

    @property
    def is_visible(self) -> bool:
        return self.morph.is_visible

    def open(
        self,
        target_xy: tuple[int, int],
        origin_xy: tuple[int, int],
        on_open: Callable[[], None] | None = None,
    ) -> None:
        self.morph.show(target_xy, origin_xy, on_open=on_open)
        self._petals.start()

    def close(self, destination_xy: tuple[int, int] | None = None) -> None:
        self._petals.stop()
        self.morph.hide(destination_xy)

    def hide_now(self) -> None:
        self._petals.stop()
        self.morph.hide_now()

    def fit_to_work_area(self, max_height: int) -> None:
        """在展开前把面板高度夹进目标显示器工作区（一次离散设置，非动画帧 resize）。

        列表区会随可用高度弹性收缩；底部按钮/全选/状态始终保留。
        """
        min_height = scaled_size(MIN_PANEL_HEIGHT, self._dpi)
        new_height = max(min_height, min(self.height_px, int(max_height)))
        if new_height == self.height_px:
            return
        self.height_px = new_height
        try:
            self.geometry(f"{self.width_px}x{self.height_px}")
        except tk.TclError:
            pass

    # -- 构建 -------------------------------------------------------------
    def _build_card(self) -> None:
        p = self._p
        palette = self._palette
        self._base = tk.Canvas(
            self, bg=palette.transparent, highlightthickness=0, bd=0
        )
        self._base.place(x=0, y=0, relwidth=1, relheight=1)
        self._base.bind("<Configure>", self._draw_card, add="+")
        self._card_size = (0, 0)

    def _draw_card(self, _event=None) -> None:
        w = self._base.winfo_width()
        h = self._base.winfo_height()
        if w < 4 or h < 4 or (w, h) == self._card_size:
            return
        self._card_size = (w, h)
        self._base.delete("all")
        palette = self._palette
        draw_round_rect(
            self._base,
            1,
            1,
            w - 2,
            h - 2,
            self._p(PANEL_CORNER_R),
            fill=palette.surface,
            outline=palette.border,
            width=max(1, self._p(1)),
        )
        # 古风装裱：内层细描边 + 四角云纹短弧，外层仍是暖色宣纸。
        inset = self._p(6)
        inner_r = max(2, self._p(PANEL_CORNER_R) - inset)
        draw_round_rect(
            self._base,
            inset,
            inset,
            w - inset,
            h - inset,
            inner_r,
            fill="",
            outline=palette.track,
            width=max(1, self._p(1)),
        )
        arc = self._p(12)
        for x0, y0, start in (
            (self._p(9), self._p(9), 180),
            (w - self._p(9) - arc * 2, self._p(9), 270),
            (self._p(9), h - self._p(9) - arc * 2, 90),
            (w - self._p(9) - arc * 2, h - self._p(9) - arc * 2, 0),
        ):
            self._base.create_arc(
                x0,
                y0,
                x0 + arc * 2,
                y0 + arc * 2,
                start=start,
                extent=90,
                style="arc",
                outline=palette.border,
                width=max(1, self._p(1)),
            )

    def _build_header(self) -> None:
        p = self._p
        palette = self._palette
        fonts = self._fonts
        head = tk.Frame(self, bg=palette.surface)
        head.pack(fill="x", padx=p(PANEL_PAD), pady=(p(12), 0))

        # 朱砂小印 + 楷体标题 + 题签小字
        seal_size = p(34)
        self._seal_canvas = tk.Canvas(
            head,
            width=seal_size,
            height=seal_size,
            bg=palette.surface,
            highlightthickness=0,
            bd=0,
        )
        self._seal_canvas.pack(side="left", padx=(0, p(10)))
        draw_round_rect(
            self._seal_canvas,
            1,
            1,
            seal_size - 1,
            seal_size - 1,
            p(5),
            fill=palette.accent,
            outline=palette.accent_pressed,
            width=max(1, p(1)),
        )
        self._seal_canvas.create_text(
            seal_size / 2.0,
            seal_size / 2.0,
            text="净",
            fill=palette.on_accent,
            font=fonts.seal,
        )

        title_box = tk.Frame(head, bg=palette.surface)
        title_box.pack(side="left")
        self._title_label = tk.Label(
            title_box,
            text="应用看板",
            bg=palette.surface,
            fg=palette.text,
            font=fonts.panel_title,
            padx=0,
            pady=0,
        )
        self._title_label.pack(anchor="w")
        self._subtitle_label = tk.Label(
            title_box,
            text="澄心 · 清尘",
            bg=palette.surface,
            fg=palette.text_dim,
            font=fonts.caption,
            padx=0,
            pady=0,
        )
        self._subtitle_label.pack(anchor="w", pady=(p(1), 0))
        self._close_btn = tk.Button(
            head,
            text="✕",
            command=self._close_clicked,
            bg=palette.surface,
            fg=palette.text_dim,
            activebackground=palette.hover,
            activeforeground=palette.text,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=palette.surface,
            highlightcolor=palette.focus_ring,
            font=fonts.body_bold,
            cursor="hand2",
            takefocus=1,
            padx=p(6),
            pady=0,
        )
        self._close_btn.pack(side="right")
        # 固定宽度预留摘要空间：数值变化不会挤动标题或关闭按钮（Zero Layout Shift）。
        self._summary_label = tk.Label(
            head,
            text="",
            bg=palette.surface,
            fg=palette.text_dim,
            font=fonts.caption,
            width=24,
            anchor="e",
            padx=0,
            pady=0,
        )
        self._summary_label.pack(side="right", padx=(0, p(8)))

    def _build_progress(self) -> None:
        p = self._p
        palette = self._palette
        self._progress_pct = 0.0
        self._bar = tk.Canvas(
            self,
            height=p(10),
            bg=palette.surface,
            highlightthickness=0,
            bd=0,
        )
        self._bar.pack(fill="x", padx=p(PANEL_PAD), pady=(p(10), 0))
        self._bar.bind("<Configure>", lambda _e: self._draw_progress(), add="+")

    def _draw_progress(self) -> None:
        bar = self._bar
        w = bar.winfo_width()
        h = bar.winfo_height()
        if w < 4 or h < 4:
            return
        bar.delete("all")
        palette = self._palette
        pad_y = max(1, self._p(2))
        r = max(1.0, (h - pad_y * 2) / 2.0)
        draw_round_rect(
            bar, 0, pad_y, w, h - pad_y, r, fill=palette.track, outline=""
        )
        pct = max(0.0, min(100.0, float(self._progress_pct)))
        if pct > 0.0:
            fill_w = max(h - pad_y * 2, w * pct / 100.0)
            fill_w = min(fill_w, w)
            draw_round_rect(
                bar, 0, pad_y, fill_w, h - pad_y, r, fill=palette.accent, outline=""
            )

    def _build_controls(self) -> None:
        p = self._p
        palette = self._palette
        fonts = self._fonts
        ctrl = tk.Frame(self, bg=palette.surface)
        ctrl.pack(fill="x", padx=p(PANEL_PAD), pady=(p(10), p(4)))

        self.autostart_var = tk.BooleanVar(master=self, value=self._initial_autostart)
        self._autostart_chk = tk.Checkbutton(
            ctrl,
            text="开机自启",
            variable=self.autostart_var,
            command=self._autostart_clicked,
            bg=palette.surface,
            fg=palette.text_dim,
            activebackground=palette.surface,
            activeforeground=palette.text,
            selectcolor=palette.accent_soft,
            highlightthickness=1,
            highlightbackground=palette.surface,
            highlightcolor=palette.focus_ring,
            bd=0,
            font=fonts.caption,
            cursor="hand2",
            takefocus=1,
            padx=0,
            pady=p(2),
        )
        self._autostart_chk.pack(side="right")

        self.search_var = tk.StringVar(master=self)
        self.search_var.trace_add("write", self._search_changed)
        self._search_entry = tk.Entry(
            ctrl,
            textvariable=self.search_var,
            bg=palette.surface_muted,
            fg=palette.text,
            insertbackground=palette.text,
            relief="flat",
            highlightthickness=1,
            highlightbackground=palette.border,
            highlightcolor=palette.accent,
            bd=0,
            width=14,
            font=fonts.body,
        )
        self._search_entry.pack(side="right", padx=(0, p(10)), ipady=p(3))
        self._search_label = tk.Label(
            ctrl,
            text="搜索",
            bg=palette.surface,
            fg=palette.text_dim,
            font=fonts.caption,
            padx=0,
            pady=0,
        )
        self._search_label.pack(side="right", padx=(0, p(5)))

    def _build_list(self) -> None:
        p = self._p
        palette = self._palette
        mid = tk.Frame(self, bg=palette.surface)
        mid.pack(fill="both", expand=True, padx=p(12), pady=(p(6), 0))
        self.canvas = tk.Canvas(
            mid,
            bg=palette.surface,
            highlightthickness=0,
            bd=0,
            takefocus=1,
            yscrollincrement=self._row_h,
        )
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        self.canvas.bind("<Motion>", self._on_motion, add="+")
        self.canvas.bind("<Leave>", self._on_canvas_leave, add="+")
        self.canvas.bind("<Button-1>", self._on_click, add="+")
        self.canvas.bind("<Up>", lambda _e: self._move_keyboard(-1))
        self.canvas.bind("<Down>", lambda _e: self._move_keyboard(1))
        self.canvas.bind("<space>", self._toggle_keyboard)
        self.canvas.bind("<Prior>", lambda _e: self._page_keyboard(-1))
        self.canvas.bind("<Next>", lambda _e: self._page_keyboard(1))
        self.canvas.bind("<FocusIn>", self._on_list_focus_in, add="+")
        # 氛围飞雪/落花：非交互 Canvas item，位于行背景/文字下层；仅面板打开时运行。
        self._petals = PetalField(
            self.canvas,
            palette=palette,
            dpi_scale=self._dpi,
            reduced_motion=self._reduced,
            high_contrast=self._high_contrast,
        )

    def _build_footer(self) -> None:
        p = self._p
        palette = self._palette
        fonts = self._fonts
        foot = tk.Frame(self, bg=palette.surface)
        foot.pack(fill="x", padx=p(PANEL_PAD), pady=(p(6), p(14)))
        self._kill_btn = tk.Button(
            foot,
            text="结束所选 (0)",
            command=self._kill_clicked,
            bg=palette.surface_muted,
            fg=palette.text_dim,
            activebackground=palette.surface_muted,
            activeforeground=palette.text_dim,
            disabledforeground=palette.text_dim,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=palette.surface_muted,
            highlightcolor=palette.focus_ring,
            font=fonts.button_bold,
            cursor="arrow",
            takefocus=1,
            width=16,
            padx=p(12),
            pady=p(7),
        )
        self._kill_btn.pack(side="right")
        # 全选紧挨在"结束所选"左侧（同样从右往左排布，先放 kill 再放全选）
        self._select_all_btn = tk.Button(
            foot,
            text="全选",
            command=self._select_all_clicked,
            bg=palette.surface,
            fg=palette.accent,
            activebackground=palette.hover,
            activeforeground=palette.accent_pressed,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=palette.surface,
            highlightcolor=palette.focus_ring,
            font=fonts.body,
            cursor="hand2",
            takefocus=1,
            width=6,
            padx=p(4),
            pady=p(7),
        )
        self._select_all_btn.pack(side="right", padx=(0, p(8)))
        self._status = StatusBadge(
            foot,
            palette=palette,
            font=fonts.caption,
            scale=self._dpi,
            text="",
            tone="neutral",
            bg=palette.surface,
        )
        self._status.pack(side="left", fill="x", expand=True, padx=(0, p(8)))

    # -- 对外更新 ---------------------------------------------------------
    def set_summary(self, text: str) -> None:
        if self._summary_label.cget("text") != text:
            self._summary_label.configure(text=text)

    def set_progress(self, pct: float) -> None:
        pct = max(0.0, min(100.0, float(pct)))
        if abs(pct - self._progress_pct) < 0.01:
            return
        self._progress_pct = pct
        self._draw_progress()

    def set_status(self, text: str, tone: str = "neutral") -> None:
        self._status.set(text, tone)

    def set_select_all(self, all_selected: bool) -> None:
        text = "取消全选" if all_selected else "全选"
        if self._select_all_btn.cget("text") != text:
            self._select_all_btn.configure(text=text)

    def set_autostart(self, enabled: bool) -> None:
        if bool(self.autostart_var.get()) != bool(enabled):
            self.autostart_var.set(bool(enabled))

    def set_kill_state(self, count: int, phase: str = "idle") -> None:
        """phase: idle / confirm / working；只切换既有按钮外观，不重建控件。"""
        palette = self._palette
        btn = self._kill_btn
        if phase == "working":
            text = "正在结束…"
            bg, fg, active_bg = palette.surface_muted, palette.text_dim, palette.surface_muted
            state, cursor = "disabled", "arrow"
        elif phase == "confirm":
            text = f"再点一次确认 ({count})"
            bg, fg, active_bg = palette.danger_pressed, palette.on_accent, palette.danger_pressed
            state, cursor = "normal", "hand2"
        elif count > 0:
            text = f"结束所选 ({count})"
            bg, fg, active_bg = palette.danger, palette.on_accent, palette.danger_pressed
            state, cursor = "normal", "hand2"
        else:
            text = "结束所选 (0)"
            bg, fg, active_bg = palette.surface_muted, palette.text_dim, palette.surface_muted
            state, cursor = "normal", "arrow"
        if btn.cget("state") != state:
            btn.configure(state=state)
        btn.configure(
            text=text,
            bg=bg,
            fg=fg,
            activebackground=active_bg,
            activeforeground=fg,
            highlightbackground=bg,
            cursor=cursor,
        )

    def refresh(self, apps: list[dict], selected: Iterable[int], filter_text: str) -> None:
        """刷新列表：结构不变时只原地改内存数字/勾选，不整版重画。"""
        selected_set = set(selected)
        self._apps = apps
        self._selected = selected_set
        self._filter_text = (filter_text or "").strip().lower()
        want = [a for a in apps if self._match(a)]
        self._visible = want
        pids = [a["pid"] for a in want]

        if pids != self._order:
            self._redraw(want)
            return
        if self._rendered_width != self._list_width():
            self._redraw(want)
            return
        # 同一 PID 的显示文案变化（极少见）时整版重画，避免错位。
        for a in want:
            if self._sig_snapshot.get(a["pid"]) != self._signature(a):
                self._redraw(want)
                return

        for index, a in enumerate(want):
            pid = a["pid"]
            sel = pid in selected_set
            if self._sel_snapshot.get(pid) != sel:
                self._apply_selection(pid, index, sel)
            mem = _mem_text(a["memory_mb"])
            if self._mem_snapshot.get(pid) != mem:
                self._mem_snapshot[pid] = mem
                self.canvas.itemconfigure(self._row_items[pid]["mem"], text=mem)
        # 选中状态集合变化后，保证键盘/悬停高亮色仍正确
        for index in {i for i in (self._hover_index, self._kbd_index) if i is not None}:
            self._paint_row(index)
        self._update_scrollregion()

    def focus_list(self) -> None:
        try:
            self.canvas.focus_set()
        except tk.TclError:
            pass

    def focus_search(self) -> None:
        try:
            self._search_entry.focus_set()
            self._search_entry.icursor("end")
        except tk.TclError:
            pass

    def clear_filter(self) -> None:
        if self.search_var.get():
            self.search_var.set("")

    # -- 列表内部 ---------------------------------------------------------
    def _match(self, app: dict) -> bool:
        f = self._filter_text
        if not f:
            return True
        return (
            f in (app.get("display") or "").lower()
            or f in app["name"].lower()
            or f in str(app["pid"])
        )

    def _signature(self, app: dict) -> tuple:
        return (app.get("display") or "", app["name"], app.get("path") or "")

    def _list_width(self) -> int:
        w = self.canvas.winfo_width()
        if w <= 1:
            # 与 mid(px=12*dpi) + canvas(fill both) 的实际宽度一致，
            # 首次显示时不会先按错误宽度画一版再因 Configure 重画。
            return max(1, self.width_px - self._p(24))
        return w

    def _view_height(self) -> int:
        h = self.canvas.winfo_height()
        if h <= 1:
            h = max(self._row_h * 4, self.height_px - self._p(170))
        return max(40, int(h))

    def _redraw(self, want: list[dict]) -> None:
        canvas = self.canvas
        palette = self._palette
        fonts = self._fonts
        p = self._p
        canvas.delete("all")
        self._row_items = {}
        self._sel_snapshot = {}
        self._mem_snapshot = {}
        self._sig_snapshot = {}
        self._order = [a["pid"] for a in want]
        self._hover_index = None
        if self._kbd_index is not None and self._kbd_index >= len(want):
            self._kbd_index = None
        self._empty_id = None

        width = self._list_width()
        self._rendered_width = width
        # 花瓣必须先于行背景/文字创建，才能位于内容下层且不拦截交互。
        self._petals.spawn(width, self._view_height())
        rh = self._row_h
        name_cy = self._pad_top + self._name_h / 2.0
        sub_cy = self._pad_top + self._name_h + self._row_gap + self._sub_h / 2.0
        max_text_w = max(p(24), width - p(46) - p(92))
        cx = p(24)
        cy_off = rh / 2.0
        r = p(8)

        for i, app in enumerate(want):
            pid = app["pid"]
            y0 = i * rh
            sel = pid in self._selected
            bg = draw_round_rect(
                canvas,
                p(4),
                y0 + 1,
                width - p(4),
                y0 + rh - 2,
                p(ROW_RADIUS),
                # 未选中行保持透明，让宣纸底与落花透出来；悬停/选中时再铺墨色高亮。
                fill=palette.selected if sel else "",
                outline="",
            )
            circle = canvas.create_oval(
                cx - r,
                y0 + cy_off - r,
                cx + r,
                y0 + cy_off + r,
                fill=palette.accent if sel else palette.surface,
                outline="" if sel else palette.border,
                width=max(1, p(1)),
            )
            check = None
            if sel:
                check = canvas.create_text(
                    cx, y0 + cy_off, text="✓", fill=palette.on_accent, font=fonts.body_bold
                )
            display = app.get("display") or app["name"]
            sub = app["name"] if display.lower() != app["name"].lower() else ""
            if sub:
                sub_text = f"{sub} · {app.get('path') or ''}"
            else:
                sub_text = app.get("path") or ""
            name_id = canvas.create_text(
                p(46),
                y0 + name_cy,
                text=_fit_text(display, fonts.body_bold, max_text_w),
                anchor="w",
                fill=palette.text,
                font=fonts.body_bold,
            )
            sub_id = canvas.create_text(
                p(46),
                y0 + sub_cy,
                text=_fit_text(sub_text, fonts.caption, max_text_w),
                anchor="w",
                fill=palette.text_dim,
                font=fonts.caption,
            )
            mem = _mem_text(app["memory_mb"])
            mem_id = canvas.create_text(
                width - p(14),
                y0 + cy_off,
                text=mem,
                anchor="e",
                fill=palette.text,
                font=fonts.num,
            )
            canvas.create_rectangle(
                p(46),
                y0 + rh - 1,
                width - p(14),
                y0 + rh,
                fill=palette.track,
                outline="",
            )
            self._row_items[pid] = {
                "bg": bg,
                "circle": circle,
                "check": check,
                "cx": cx,
                "cy": y0 + cy_off,
                "name": name_id,
                "sub": sub_id,
                "mem": mem_id,
                "signature": self._signature(app),
            }
            self._sel_snapshot[pid] = sel
            self._mem_snapshot[pid] = mem
            self._sig_snapshot[pid] = self._signature(app)

        if not want:
            h = self._view_height()
            empty_text = "没有匹配的应用" if self._filter_text else "还没有可清理的应用"
            self._empty_id = canvas.create_text(
                width / 2.0,
                h / 2.0,
                text=empty_text,
                fill=palette.text_dim,
                font=fonts.body,
            )
        self._update_scrollregion()
        canvas.yview_moveto(0.0)

    def _update_scrollregion(self) -> None:
        content_h = len(self._order) * self._row_h
        self.canvas.configure(scrollregion=(0, 0, self._rendered_width, content_h))

    def _apply_selection(self, pid: int, index: int, selected: bool) -> None:
        items = self._row_items.get(pid)
        if items is None:
            return
        canvas = self.canvas
        palette = self._palette
        fonts = self._fonts
        active = index in (self._hover_index, self._kbd_index)
        canvas.itemconfigure(
            items["bg"],
            fill=palette.selected if selected else (palette.hover if active else ""),
        )
        canvas.itemconfigure(
            items["circle"],
            fill=palette.accent if selected else palette.surface,
            outline="" if selected else palette.border,
        )
        if selected and items["check"] is None:
            items["check"] = canvas.create_text(
                items["cx"], items["cy"], text="✓", fill=palette.on_accent, font=fonts.body_bold
            )
        elif not selected and items["check"] is not None:
            canvas.delete(items["check"])
            items["check"] = None
        self._sel_snapshot[pid] = selected

    def _paint_row(self, index: int | None) -> None:
        if index is None or not (0 <= index < len(self._order)):
            return
        pid = self._order[index]
        items = self._row_items.get(pid)
        if items is None:
            return
        sel = pid in self._selected
        active = index in (self._hover_index, self._kbd_index)
        palette = self._palette
        self.canvas.itemconfigure(
            items["bg"],
            fill=palette.selected if sel else (palette.hover if active else ""),
        )

    # -- 事件 -------------------------------------------------------------
    def _row_index_from_y(self, y: int) -> int | None:
        if not self._order:
            return None
        cy = self.canvas.canvasy(y)
        idx = int(cy // self._row_h)
        if 0 <= idx < len(self._order):
            return idx
        return None

    def _on_motion(self, event) -> None:
        old = self._hover_index
        old_kbd = self._kbd_index
        idx = self._row_index_from_y(event.y)
        self._hover_index = idx
        self._kbd_index = None
        if idx != old or old_kbd is not None:
            for i in {old, old_kbd, idx}:
                self._paint_row(i)

    def _on_canvas_leave(self, _event=None) -> None:
        old = self._hover_index
        if old is None:
            return
        self._hover_index = None
        self._paint_row(old)

    def _on_click(self, event) -> None:
        idx = self._row_index_from_y(event.y)
        if idx is not None:
            self._on_toggle_pid(self._order[idx])
        self.canvas.focus_set()

    def _on_list_focus_in(self, _event=None) -> None:
        if self._kbd_index is None and self._order:
            old = self._kbd_index
            self._kbd_index = 0
            for i in {old, self._kbd_index}:
                self._paint_row(i)

    def _move_keyboard(self, delta: int) -> str:
        if not self._order:
            return "break"
        old_hover = self._hover_index
        old_kbd = self._kbd_index
        self._hover_index = None
        base = old_kbd if old_kbd is not None else (0 if delta > 0 else len(self._order) - 1)
        idx = max(0, min(len(self._order) - 1, base + (delta if old_kbd is not None else 0)))
        self._kbd_index = idx
        for i in {old_hover, old_kbd, idx}:
            self._paint_row(i)
        items = self._row_items.get(self._order[idx])
        if items is not None:
            try:
                self.canvas.see(items["bg"])
            except tk.TclError:
                pass
        return "break"

    def _page_keyboard(self, direction: int) -> str:
        if not self._order:
            return "break"
        h = max(self._row_h, self.canvas.winfo_height())
        rows = max(1, int(h // self._row_h) - 1)
        old_hover = self._hover_index
        old_kbd = self._kbd_index
        self._hover_index = None
        base = old_kbd if old_kbd is not None else 0
        self._kbd_index = max(0, min(len(self._order) - 1, base + direction * rows))
        for i in {old_hover, old_kbd, self._kbd_index}:
            self._paint_row(i)
        items = self._row_items.get(self._order[self._kbd_index])
        if items is not None:
            try:
                self.canvas.see(items["bg"])
            except tk.TclError:
                pass
        return "break"

    def _toggle_keyboard(self, _event=None) -> str:
        idx = self._kbd_index if self._kbd_index is not None else self._hover_index
        if idx is not None and 0 <= idx < len(self._order):
            self._on_toggle_pid(self._order[idx])
        return "break"

    def _on_wheel(self, event) -> None:
        # 面板不可见或指针不在列表区域时，不吞滚轮事件。
        if not self.morph.wants_open:
            return
        try:
            px, py = self.winfo_pointerxy()
            x0 = self.canvas.winfo_rootx()
            y0 = self.canvas.winfo_rooty()
            x1 = x0 + self.canvas.winfo_width()
            y1 = y0 + self.canvas.winfo_height()
        except tk.TclError:
            return
        if not (x0 <= px <= x1 and y0 <= py <= y1):
            return
        delta = getattr(event, "delta", 0)
        if not delta:
            return
        steps = -int(delta / 120)
        if steps == 0:
            steps = -1 if delta > 0 else 1
        self.canvas.yview_scroll(steps, "units")

    def _on_canvas_configure(self, event) -> None:
        if abs(event.width - self._rendered_width) <= 1:
            return
        if self._resize_job is not None:
            return
        self._resize_job = self.after_idle(self._flush_resize)

    def _flush_resize(self) -> None:
        self._resize_job = None
        if self._destroyed:
            return
        if self._visible:
            self._redraw(self._visible)

    def _search_changed(self, *_args) -> None:
        text = self.search_var.get()
        if self._filter_text != text.strip().lower():
            self._on_filter_changed(text)

    def _select_all_clicked(self) -> None:
        self._on_toggle_all(list(self._order))

    def _autostart_clicked(self) -> None:
        self._on_autostart(bool(self.autostart_var.get()))

    def _kill_clicked(self) -> None:
        self._on_kill()

    def _close_clicked(self) -> None:
        self._on_close()

    def _focus_search_event(self, _event=None) -> str:
        self.focus_search()
        return "break"

    def destroy(self) -> None:
        self._destroyed = True
        if self._resize_job is not None:
            try:
                self.after_cancel(self._resize_job)
            except tk.TclError:
                pass
            self._resize_job = None
        try:
            self._petals.destroy()
        except Exception:
            pass
        try:
            self.morph.stop()
        except Exception:
            pass
        try:
            self.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass
        super().destroy()
