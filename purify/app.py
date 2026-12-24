"""Purify 主应用：装配 Motion System、交互原语与进程清理业务。"""

from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from datetime import datetime

import psutil

from . import autostart, tray, window
from .components.drag import DragSnapController
from .components.feedback import PressFeedback, Toast, Tooltip
from .components.number import AnimatedNumber
from .components.orb import FloatingOrb
from .config import AppSettings, SettingsStore
from .geometry import Rect, monitors_from_work_areas
from .motion import (
    TIMING,
    TK_TICKER_FPS,
    MotionScheduler,
    detect_preferences,
)
from .panel import PanelView
from .scanner import kill_pids, scan_user_apps
from .state import OrbState, OrbStateMachine
from .theme import (
    BALL_BASE_SIZE,
    BALL_SCREEN_MARGIN,
    PANEL_GAP,
    SCALE_PRESETS,
    get_palette,
)
from .typography import build_fonts, build_orb_fonts


SCAN_INTERVAL_S = 3.0


class PurifyApp(tk.Tk):
    """常驻悬浮球：悬停即响应、点击立即展开、可缩放、拖拽速度吸附。"""

    def __init__(
        self,
        *,
        settings_store: SettingsStore | None = None,
        start_worker: bool = True,
    ) -> None:
        # DPI 感知必须在创建 Tk 之前；main.py 已调用一次，这里保证直接实例化也安全。
        try:
            window.enable_dpi_awareness()
        except Exception:
            pass

        self._closed = False
        self._prefs = detect_preferences()
        self._reduced = self._prefs.reduced_motion
        self._palette = get_palette(self._prefs.high_contrast)
        self._settings_store = settings_store or SettingsStore()
        self._settings: AppSettings = self._settings_store.load()
        self._scale = self._nearest_scale(self._settings.scale)

        super().__init__()
        self.withdraw()
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-transparentcolor", self._palette.transparent)
        except tk.TclError:
            pass
        self.configure(
            bg=self._palette.transparent, highlightthickness=0, bd=0
        )

        try:
            dpi = window.dpi_for_window(self.winfo_id())
        except Exception:
            dpi = window.system_dpi()
        self._dpi_scale = max(0.75, float(dpi) / 96.0)

        self._scheduler = MotionScheduler(
            self, fps=TK_TICKER_FPS, reduced_motion=self._reduced
        )
        self._fsm = OrbStateMachine()
        self._orb_hovered = False
        self._total_ram_mb = max(1.0, psutil.virtual_memory().total / 1048576.0)
        self._last_scan_time = datetime.now()

        # 业务状态
        self._apps: list[dict] = []
        self._apps_mb = 0.0
        self._selected: set[int] = set()
        self._filter_text = ""
        self._kill_phase = "idle"  # idle / confirm / working
        self._confirm_job = None
        self._poll_job = None
        self._fullscreen_job = None
        self._tooltip_job = None
        self._panel_focus_job = None
        self._hidden_for_fullscreen = False
        self._minimized_to_tray = False
        self._tray = None
        self._tray_failed = False
        self._tray_events: queue.SimpleQueue = queue.SimpleQueue()
        self._tray_poll_job = None
        self._panel_had_focus = False
        self._queue: queue.Queue = queue.Queue()
        self._wake = threading.Event()
        self._stop = threading.Event()

        # UI 句柄（_build_ui 创建）
        self._closing_ui = True
        self._panel: PanelView | None = None
        self._orb: FloatingOrb | None = None
        self._press: PressFeedback | None = None
        self._tooltip: Tooltip | None = None
        self._toast: Toast | None = None
        self._drag: DragSnapController | None = None
        self._fonts = None
        self._orb_fonts = None
        self._ball_size = BALL_BASE_SIZE
        self._ball_x = 0
        self._ball_y = 0

        self._autostart_var = tk.BooleanVar(master=self, value=self._is_autostart_enabled())
        self._auto_hide_var = tk.BooleanVar(
            master=self, value=bool(self._settings.auto_hide_fullscreen)
        )
        self._menu_scale_var = tk.DoubleVar(master=self, value=self._scale)
        self._menu_cfg: dict = {
            "bg": self._palette.surface,
            "fg": self._palette.text,
            "activebackground": self._palette.selected,
            "activeforeground": self._palette.text,
            "disabledforeground": self._palette.text_dim,
            "bd": 0,
        }

        self._init_numbers()
        self._build_ui()
        self._place_ball_initial()
        self.bind("<Button-3>", self._show_menu)
        self.protocol("WM_DELETE_WINDOW", self.quit_app)

        self._push_all_numbers()
        self.deiconify()
        self.lift()

        if start_worker:
            self._start_worker()
            self._poll_job = self.after(TIMING["poll_ms"], self._poll)
            self._fullscreen_job = self.after(
                TIMING["fullscreen_poll"], self._fullscreen_tick
            )

    # ------------------------------------------------------------------
    # 初始化与装配
    # ------------------------------------------------------------------
    def _is_autostart_enabled(self) -> bool:
        try:
            return bool(autostart.is_enabled())
        except Exception:
            return False

    @staticmethod
    def _nearest_scale(value: float) -> float:
        try:
            value = float(value)
        except (TypeError, ValueError):
            value = 1.0
        return min(SCALE_PRESETS, key=lambda preset: abs(preset - value))

    def _init_numbers(self) -> None:
        self._pct_num = AnimatedNumber(
            0.0,
            lambda value: f"{value:.0f}%",
            self._scheduler,
            lambda _text: self._push_orb_data(),
            reduced_motion=self._reduced,
        )
        self._count_num = AnimatedNumber(
            0.0,
            lambda value: f"{max(0, int(round(value)))} 个应用",
            self._scheduler,
            lambda _text: self._push_orb_data(),
            reduced_motion=self._reduced,
        )
        self._summary_num = AnimatedNumber(
            0.0,
            self._format_summary,
            self._scheduler,
            lambda text: self._set_panel_summary(text),
            reduced_motion=self._reduced,
        )

    def _format_summary(self, mb: float) -> str:
        total = self._total_ram_mb
        pct = mb / total * 100.0 if total > 0 else 0.0
        return f"{mb / 1024:.1f}GB/{total / 1024:.0f}GB ({pct:.0f}%)"

    def _set_panel_summary(self, text: str) -> None:
        if self._panel is not None and not self._closing_ui:
            self._panel.set_summary(text)

    def _push_orb_data(self) -> None:
        if self._orb is not None and not self._closing_ui:
            self._orb.set_data(self._pct_num.text, self._count_num.text)

    def _push_all_numbers(self) -> None:
        # 重建 UI 后确保显示值与动画目标一致
        self._pct_num.snap(self._pct_num.target)
        self._count_num.snap(self._count_num.target)
        self._summary_num.snap(self._summary_num.target)
        self._push_orb_data()
        self._set_panel_summary(self._summary_num.text)

    def _compute_ball_size(self) -> int:
        vis = self._dpi_scale * self._scale
        f = self._orb_fonts
        content = (
            f.title.metrics("linespace")
            + f.pct.metrics("linespace")
            + 2 * f.mem.metrics("linespace")
            + (2 + 4 + 6 + 8 + 12) * vis
        )
        return max(int(round(BALL_BASE_SIZE * vis)), int(round(content)))

    def _build_ui(self) -> None:
        self._closing_ui = True
        self._fonts = build_fonts(
            self, self._dpi_scale, self._prefs.high_contrast
        )
        self._orb_fonts = build_orb_fonts(self, self._dpi_scale * self._scale)
        self._ball_size = self._compute_ball_size()
        self._create_orb()
        self._press = PressFeedback(
            self._scheduler,
            self._orb.set_press,
            reduced_motion=self._reduced,
        )
        self._create_panel()
        self._create_overlays()
        if self._drag is None:
            vis = self._dpi_scale
            self._drag = DragSnapController(
                self,
                scheduler=self._scheduler,
                move_to=self._move_ball,
                get_origin=lambda: (self._ball_x, self._ball_y),
                get_size=lambda: self._ball_size,
                get_monitors=self._monitors,
                on_click=self._on_ball_click,
                on_state=self._on_drag_state,
                on_settled=self._on_drag_settled,
                reduced_motion=self._reduced,
                drag_threshold=TIMING["drag_threshold"] * vis,
                resistance=0.28,
                max_overshoot=64.0 * vis,
                snap_margin=int(round(BALL_SCREEN_MARGIN * vis)),
                fling_speed=650.0 * vis,
                corner_zone=96.0 * vis,
            )
        self._closing_ui = False

    def _create_orb(self) -> None:
        self._orb = FloatingOrb(
            self,
            scheduler=self._scheduler,
            palette=self._palette,
            fonts=self._orb_fonts,
            size=self._ball_size,
            visual_scale=self._dpi_scale * self._scale,
            reduced_motion=self._reduced,
            on_hover_changed=self._on_orb_hover,
        )
        self._orb.pack(fill="both", expand=True)
        self._orb.bind("<ButtonPress-1>", self._on_ball_press, add="+")
        self._orb.bind("<B1-Motion>", self._on_ball_motion, add="+")
        self._orb.bind("<ButtonRelease-1>", self._on_ball_release, add="+")
        self._orb.bind("<MouseWheel>", self._on_ball_wheel, add="+")

    def _create_panel(self) -> None:
        self._panel = PanelView(
            self,
            scheduler=self._scheduler,
            palette=self._palette,
            fonts=self._fonts,
            dpi_scale=self._dpi_scale,
            reduced_motion=self._reduced,
            high_contrast=self._prefs.high_contrast,
            autostart_enabled=bool(self._autostart_var.get()),
            on_toggle_pid=self._on_toggle_pid,
            on_toggle_all=self._on_toggle_all,
            on_filter_changed=self._on_filter_changed,
            on_kill=self._on_kill_clicked,
            on_autostart=self._on_autostart_clicked,
            on_close=self._on_panel_close_requested,
            on_escape=self.hide_panel,
        )
        self._panel.bind("<FocusOut>", self._on_panel_focus_out, add="+")
        self._panel.bind("<FocusIn>", self._on_panel_focus_in, add="+")

    def _create_overlays(self) -> None:
        self._tooltip = Tooltip(
            self,
            scheduler=self._scheduler,
            palette=self._palette,
            font=self._fonts.tooltip,
            scale=self._dpi_scale,
            monitors=self._monitors,
            reduced_motion=self._reduced,
        )
        self._toast = Toast(
            self,
            scheduler=self._scheduler,
            palette=self._palette,
            font=self._fonts.toast,
            scale=self._dpi_scale,
            monitors=self._monitors,
            reduced_motion=self._reduced,
        )

    def _teardown_ui(self) -> None:
        self._closing_ui = True
        self._panel_had_focus = False
        self._cancel_tooltip_job()
        self._cancel_panel_focus_job()
        if self._press is not None:
            self._press.stop()
        if self._drag is not None:
            self._drag.stop()
        self._scheduler.cancel_all()
        for widget_name in ("_tooltip", "_toast", "_panel", "_orb"):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                try:
                    widget.destroy()
                except Exception:
                    pass
                setattr(self, widget_name, None)

    # ------------------------------------------------------------------
    # 显示器 / 位置
    # ------------------------------------------------------------------
    def _monitors(self) -> list[Rect]:
        try:
            rects = monitors_from_work_areas(window.list_work_areas())
        except Exception:
            rects = []
        if not rects:
            rects = [
                Rect(
                    0,
                    0,
                    max(1, self.winfo_screenwidth()),
                    max(1, self.winfo_screenheight()),
                )
            ]
        return rects

    def _monitor_for_point(self, x: float, y: float) -> Rect:
        monitors = self._monitors()
        for monitor in monitors:
            if monitor.left <= x <= monitor.right and monitor.top <= y <= monitor.bottom:
                return monitor
        return min(
            monitors,
            key=lambda m: (
                max(m.left - x, 0, x - m.right) ** 2
                + max(m.top - y, 0, y - m.bottom) ** 2
            ),
        )

    def _constrain_ball(self, x: float, y: float, size: int) -> tuple[int, int]:
        margin = int(round(BALL_SCREEN_MARGIN * self._dpi_scale))
        monitor = self._monitor_for_point(x + size / 2.0, y + size / 2.0)
        low_x = monitor.left + margin
        high_x = max(low_x, monitor.right - size - margin)
        low_y = monitor.top + margin
        high_y = max(low_y, monitor.bottom - size - margin)
        return (
            int(round(max(low_x, min(float(x), high_x)))),
            int(round(max(low_y, min(float(y), high_y)))),
        )

    def _place_ball_initial(self) -> None:
        size = self._ball_size
        saved = self._settings
        usable = False
        if saved.x is not None and saved.y is not None:
            cx = saved.x + size / 2.0
            cy = saved.y + size / 2.0
            usable = any(
                m.left - size * 0.4 <= cx <= m.right + size * 0.4
                and m.top - size * 0.4 <= cy <= m.bottom + size * 0.4
                for m in self._monitors()
            )
            x, y = saved.x, saved.y
        if not usable:
            monitor = self._monitors()[0]
            margin = int(round(BALL_SCREEN_MARGIN * self._dpi_scale))
            x = monitor.right - size - margin
            y = monitor.bottom - size - margin
        x, y = self._constrain_ball(x, y, size)
        self._ball_x, self._ball_y = x, y
        self._apply_ball_geometry(x, y)

    def _apply_ball_geometry(self, x: int, y: int) -> None:
        """一次性设置窗口尺寸与位置（用于初始化/缩放/恢复，不在动画帧里调用）。"""
        self._ball_x = int(round(x))
        self._ball_y = int(round(y))
        self.geometry(
            f"{self._ball_size}x{self._ball_size}+{self._ball_x}+{self._ball_y}"
        )

    def _move_ball(self, x: int, y: int) -> None:
        x = int(round(x))
        y = int(round(y))
        if x == self._ball_x and y == self._ball_y:
            return
        self._ball_x = x
        self._ball_y = y
        self.geometry(f"+{x}+{y}")

    def _save_settings(self, *, x: int | None = None, y: int | None = None) -> None:
        self._settings.scale = self._scale
        self._settings.x = self._ball_x if x is None else int(x)
        self._settings.y = self._ball_y if y is None else int(y)
        self._settings.auto_hide_fullscreen = bool(self._auto_hide_var.get())
        self._settings_store.save(self._settings)

    # ------------------------------------------------------------------
    # 悬浮球输入
    # ------------------------------------------------------------------
    def _on_ball_press(self, event) -> None:
        if self._hidden_for_fullscreen or self._closing_ui:
            return
        if self._kill_phase != "working":
            self._fsm.set(OrbState.PRESSED)
        self._cancel_tooltip_job()
        if self._tooltip is not None:
            self._tooltip.hide()
        if self._press is not None:
            self._press.press()
        if self._drag is not None:
            self._drag.press(event)

    def _on_ball_motion(self, event) -> None:
        if self._drag is not None:
            self._drag.motion(event)

    def _on_ball_release(self, event) -> None:
        if self._press is not None:
            self._press.release()
        if self._drag is not None:
            self._drag.release(event)

    def _on_ball_wheel(self, event) -> None:
        if self._hidden_for_fullscreen or not getattr(event, "delta", 0):
            return
        self._step_scale(1 if event.delta > 0 else -1)

    def _on_orb_hover(self, hovered: bool) -> None:
        self._orb_hovered = bool(hovered)
        if not hovered:
            self._cancel_tooltip_job()
            if self._tooltip is not None:
                self._tooltip.hide()
            self._settle_ball_state()
            return
        if self._hidden_for_fullscreen or (
            self._drag is not None and self._drag.state != "idle"
        ):
            return
        if self._panel is not None and self._panel.wants_open:
            return
        self._cancel_tooltip_job()
        self._tooltip_job = self.after(
            TIMING["tooltip_delay"], self._show_orb_tooltip
        )
        self._settle_ball_state()

    def _settle_ball_state(self) -> None:
        """把状态机收敛到球体主状态；面板张开/进行中任务不覆盖。"""
        if self._kill_phase == "working":
            self._fsm.set(OrbState.ACCELERATING)
            return
        if self._panel is not None and self._panel.wants_open:
            return
        if self._drag is not None and self._drag.state != "idle":
            return
        self._fsm.set(OrbState.HOVER if self._orb_hovered else OrbState.IDLE)

    def _show_orb_tooltip(self) -> None:
        self._tooltip_job = None
        if self._hidden_for_fullscreen or self._tooltip is None:
            return
        if self._drag is not None and self._drag.state != "idle":
            return
        if self._panel is not None and self._panel.wants_open:
            return
        self._tooltip.show(
            "点击展开 · 拖动移动 · 滚轮缩放",
            self._ball_x + self._ball_size // 2,
            self._ball_y,
            placement="above",
        )

    def _cancel_tooltip_job(self) -> None:
        if self._tooltip_job is not None:
            try:
                self.after_cancel(self._tooltip_job)
            except tk.TclError:
                pass
            self._tooltip_job = None

    def _show_toast(self, text: str) -> None:
        self._cancel_tooltip_job()
        if self._tooltip is not None:
            self._tooltip.hide()
        if self._toast is not None and not self._hidden_for_fullscreen:
            self._toast.show(
                text,
                self._ball_x + self._ball_size // 2,
                self._ball_y,
                placement="above",
            )

    # ------------------------------------------------------------------
    # 缩放
    # ------------------------------------------------------------------
    def _step_scale(self, delta: int) -> None:
        idx = min(
            range(len(SCALE_PRESETS)),
            key=lambda i: abs(SCALE_PRESETS[i] - self._scale),
        )
        new_idx = max(0, min(len(SCALE_PRESETS) - 1, idx + delta))
        if new_idx == idx:
            return
        self._set_scale(SCALE_PRESETS[new_idx])

    def _set_scale(self, value: float) -> None:
        scale = self._nearest_scale(value)
        self._menu_scale_var.set(scale)
        if abs(scale - self._scale) < 1e-6 or self._hidden_for_fullscreen:
            return
        if self._closing_ui:
            return
        if self._panel is not None and (self._panel.wants_open or self._panel.is_visible):
            self._close_panel_now()
        self._cancel_tooltip_job()
        if self._tooltip is not None:
            self._tooltip.hide()
        if self._drag is not None and self._drag.state != "idle":
            return  # 拖拽/吸附中不允许缩放，等落位后再操作
        center_x = self._ball_x + self._ball_size / 2.0
        center_y = self._ball_y + self._ball_size / 2.0

        self._scale = scale
        self._settings.scale = scale
        self._orb_fonts = build_orb_fonts(self, self._dpi_scale * self._scale)
        if self._press is not None:
            self._press.stop()
        old = self._orb
        self._orb = None
        if old is not None:
            old.destroy()
        self._ball_size = self._compute_ball_size()
        self._create_orb()
        self._press = PressFeedback(
            self._scheduler,
            self._orb.set_press,
            reduced_motion=self._reduced,
        )
        x = int(round(center_x - self._ball_size / 2.0))
        y = int(round(center_y - self._ball_size / 2.0))
        x, y = self._constrain_ball(x, y, self._ball_size)
        self._apply_ball_geometry(x, y)
        self._save_settings()
        self._push_orb_data()
        self._orb_hovered = False
        self._settle_ball_state()
        self._show_toast(f"大小 {int(round(scale * 100))}%")

    # ------------------------------------------------------------------
    # 拖拽状态与 DPI 刷新
    # ------------------------------------------------------------------
    def _on_drag_state(self, state: str) -> None:
        if state == "dragging":
            self._cancel_tooltip_job()
            if self._tooltip is not None:
                self._tooltip.hide()
            if self._panel is not None and (
                self._panel.wants_open or self._panel.is_visible
            ):
                self._close_panel_now()
            self._cancel_confirm()
        # 清理进行中保持 ACCELERATING，不让按压/拖拽把状态机带出合法迁移表。
        if self._kill_phase == "working":
            if state == "idle":
                self._settle_ball_state()
            return
        if state == "pressed":
            self._fsm.set(OrbState.PRESSED)
        elif state == "dragging":
            self._fsm.set(OrbState.DRAGGING)
        elif state == "snapping":
            self._fsm.set(OrbState.SNAPPING)
        elif state == "idle":
            self._settle_ball_state()

    def _on_drag_settled(self, x: int, y: int) -> None:
        if self._closed:
            return
        self._ball_x, self._ball_y = int(x), int(y)
        self._save_settings(x=self._ball_x, y=self._ball_y)
        self._settle_ball_state()
        # 落位后再检查目标显示器的 DPI：跨屏到不同缩放比时按需重建一次 UI。
        try:
            self.update_idletasks()
            dpi = window.dpi_for_window(self.winfo_id())
            new_scale = max(0.75, float(dpi) / 96.0)
            if abs(new_scale - self._dpi_scale) >= 0.01:
                self._apply_dpi_scale(new_scale)
        except Exception:
            pass

    def _apply_dpi_scale(self, new_scale: float) -> None:
        """跨屏 DPI 改变时重建一次 UI（不是逐帧），保留位置中心与业务状态。"""
        old_center_x = self._ball_x + self._ball_size / 2.0
        old_center_y = self._ball_y + self._ball_size / 2.0
        self._teardown_ui()
        self._dpi_scale = float(new_scale)
        self._build_ui()
        x = int(round(old_center_x - self._ball_size / 2.0))
        y = int(round(old_center_y - self._ball_size / 2.0))
        x, y = self._constrain_ball(x, y, self._ball_size)
        self._apply_ball_geometry(x, y)
        self._push_all_numbers()
        self._save_settings(x=x, y=y)
        self._orb_hovered = False
        self._fsm.set(OrbState.IDLE)
        if self._hidden_for_fullscreen:
            self.withdraw()

    # ------------------------------------------------------------------
    # 面板显隐 / 定位 / 失焦
    # ------------------------------------------------------------------
    def _on_ball_click(self) -> None:
        self._cancel_tooltip_job()
        if self._tooltip is not None:
            self._tooltip.hide()
        self._cancel_panel_focus_job()
        if self._panel is None:
            return
        if self._panel.wants_open:
            self._close_panel_animated()
        else:
            self._open_panel_animated()

    def _open_panel_animated(self) -> None:
        if self._panel is None or self._panel.wants_open or self._hidden_for_fullscreen:
            return
        self._cancel_confirm()
        self._cancel_panel_focus_job()
        target, origin = self._panel_geometry()
        self._refresh_panel(force=True)
        self._update_panel_chrome(status=True)
        self._fsm.set(OrbState.EXPANDING)
        self._panel.open(target, origin, on_open=self._on_panel_opened)
        # 立即请求焦点，面板虽在淡入/移动，键盘已可用且不会锁住输入。
        self._panel.focus_list()
        self._panel_had_focus = self._panel_focus_is_inside()

    def _on_panel_opened(self) -> None:
        if self._panel is None or not self._panel.wants_open:
            return
        if self._kill_phase == "working":
            self._fsm.set(OrbState.ACCELERATING)
        else:
            self._fsm.set(OrbState.EXPANDED)

    def _close_panel_animated(self) -> None:
        if self._panel is None:
            return
        self._cancel_panel_focus_job()
        self._cancel_confirm()
        self._panel_had_focus = False
        if self._panel.wants_open:
            _target, origin = self._panel_geometry()
            self._panel.close(origin)
        self._settle_ball_state()

    def _close_panel_now(self) -> None:
        self._cancel_panel_focus_job()
        self._panel_had_focus = False
        if self._panel is not None:
            try:
                self._panel.hide_now()
            except Exception:
                pass
        self._settle_ball_state()

    def hide_panel(self, event=None) -> None:
        """收起看板（Esc、失焦、再次点击球走这里；球保持常驻）。"""
        self._close_panel_animated()

    def _on_panel_close_requested(self) -> None:
        """面板右上角 ✕：像桌面应用一样“关闭到托盘”，球与面板一起收进通知区。

        Esc、点击面板外、再次点击悬浮球仍然只收起看板，不隐藏常驻球。
        """
        self.minimize_to_tray()

    def _panel_geometry(self) -> tuple[tuple[int, int], tuple[int, int]]:
        panel = self._panel
        if panel is None:
            return (0, 0), (0, 0)
        bx, by, bw = self._ball_x, self._ball_y, self._ball_size
        cx, cy = bx + bw / 2.0, by + bw / 2.0
        monitor = self._monitor_for_point(cx, cy)
        gap = int(round(PANEL_GAP * self._dpi_scale))
        margin = int(round(PANEL_GAP * self._dpi_scale))
        pw, ph = panel.width_px, panel.height_px
        max_x = max(monitor.left + margin, monitor.right - pw - margin)
        # 极小屏/高缩放比下先按工作区可用高度收缩一次面板，避免底部按钮溢出屏幕。
        available_h = int(monitor.height - 2 * margin)
        if available_h > 0:
            panel.fit_to_work_area(available_h)
            ph = panel.height_px
        max_y = max(monitor.top + margin, monitor.bottom - ph - margin)

        if bx + bw + gap <= monitor.right - margin - pw + 0.5:
            x = bx + bw + gap
        elif bx - gap - pw >= monitor.left + margin - 0.5:
            x = bx - gap - pw
        else:
            x = cx - pw / 2.0
        y = cy - ph / 2.0
        x = max(monitor.left + margin, min(x, max_x))
        y = max(monitor.top + margin, min(y, max_y))

        # 展开起点：窗口以球心为中心（被夹在显示器工作区内），形成球→面板的连续感。
        ox = cx - pw / 2.0
        oy = cy - ph / 2.0
        ox = max(monitor.left + margin, min(ox, max_x))
        oy = max(monitor.top + margin, min(oy, max_y))
        return (int(round(x)), int(round(y))), (int(round(ox)), int(round(oy)))

    def _panel_focus_is_inside(self) -> bool:
        panel = self._panel
        if panel is None:
            return False
        try:
            focus = self.focus_get()
        except Exception:
            return False
        if focus is None:
            return False
        try:
            return focus.winfo_toplevel() is panel
        except Exception:
            return False

    def _on_panel_focus_in(self, _event=None) -> None:
        if self._panel_focus_is_inside():
            self._panel_had_focus = True
            self._cancel_panel_focus_job()

    def _on_panel_focus_out(self, _event=None) -> None:
        if self._closing_ui or self._panel is None or not self._panel.wants_open:
            return
        if self._panel_focus_is_inside():
            self._panel_had_focus = True
            return
        # 某些桌面环境里 deiconify 不会立刻拿到焦点；从未获得过焦点时
        # 不能用 FocusOut 自动收起，否则面板会“一闪就没”。
        if not self._panel_had_focus:
            return
        self._cancel_panel_focus_job()
        self._panel_focus_job = self.after(
            TIMING["focus_out_check"], self._check_panel_focus
        )

    def _check_panel_focus(self) -> None:
        self._panel_focus_job = None
        if self._closed or self._closing_ui or self._panel is None:
            return
        if not self._panel.wants_open:
            return
        if self._panel_focus_is_inside():
            self._panel_had_focus = True
            return
        if not self._panel_had_focus:
            return
        if self._drag is not None and self._drag.state != "idle":
            return
        self._close_panel_animated()

    def _cancel_panel_focus_job(self) -> None:
        if self._panel_focus_job is not None:
            try:
                self.after_cancel(self._panel_focus_job)
            except tk.TclError:
                pass
            self._panel_focus_job = None

    # ------------------------------------------------------------------
    # 列表 / 选择 / 过滤
    # ------------------------------------------------------------------
    def _app_matches(self, app: dict) -> bool:
        f = self._filter_text
        if not f:
            return True
        return (
            f in (app.get("display") or "").lower()
            or f in app["name"].lower()
            or f in str(app["pid"])
        )

    def _selected_alive_count(self) -> int:
        alive = {a["pid"] for a in self._apps}
        return sum(1 for pid in self._selected if pid in alive)

    def _sync_kill_state(self) -> None:
        if self._panel is None or self._closing_ui:
            return
        count = self._selected_alive_count()
        phase = self._kill_phase
        if phase not in ("idle", "confirm", "working"):
            phase = "idle"
        self._panel.set_kill_state(count, phase)

    def _refresh_panel(self, *, force: bool = False) -> None:
        panel = self._panel
        if panel is None or self._closing_ui:
            return
        if not force and not (panel.wants_open or panel.is_visible):
            return
        panel.refresh(self._apps, self._selected, self._filter_text)
        if self._kill_phase != "working":
            self._sync_kill_state()
        visible = [a for a in self._apps if self._app_matches(a)]
        all_selected = bool(visible) and all(
            a["pid"] in self._selected for a in visible
        )
        panel.set_select_all(all_selected)

    def _update_panel_chrome(self, *, status: bool = False) -> None:
        panel = self._panel
        if panel is None or self._closing_ui:
            return
        pct = (
            self._apps_mb / self._total_ram_mb * 100.0
            if self._total_ram_mb > 0
            else 0.0
        )
        panel.set_summary(self._summary_num.text)
        panel.set_progress(pct)
        if status and self._kill_phase == "idle":
            panel.set_status(
                f"共 {len(self._apps)} 个 · 上次刷新 {self._last_scan_time:%H:%M:%S}",
                "neutral",
            )

    def _on_toggle_pid(self, pid: int) -> None:
        if self._kill_phase == "working":
            return
        self._cancel_confirm()
        if pid in self._selected:
            self._selected.discard(pid)
        else:
            self._selected.add(pid)
        self._refresh_panel()

    def _on_toggle_all(self, visible_pids: list[int]) -> None:
        if self._kill_phase == "working":
            return
        self._cancel_confirm()
        pids = set(visible_pids)
        if pids and all(pid in self._selected for pid in pids):
            self._selected.difference_update(pids)
        else:
            self._selected.update(pids)
        self._refresh_panel()

    def _on_filter_changed(self, text: str) -> None:
        self._filter_text = (text or "").strip().lower()
        if self._kill_phase == "working":
            return
        self._cancel_confirm()
        self._refresh_panel()

    # ------------------------------------------------------------------
    # 结束进程：两段式确认 + 明确进度/成功/失败反馈
    # ------------------------------------------------------------------
    def _on_kill_clicked(self) -> None:
        if self._panel is None or self._kill_phase == "working":
            return
        alive = {a["pid"]: a["name"] for a in self._apps}
        pids = [pid for pid in self._selected if pid in alive]
        if not pids:
            self._panel.set_status("先点行勾选要结束的应用", "warning")
            return
        if self._kill_phase != "confirm":
            self._kill_phase = "confirm"
            if self._confirm_job is not None:
                self.after_cancel(self._confirm_job)
            self._confirm_job = self.after(
                TIMING["confirm"], self._on_confirm_timeout
            )
            self._sync_kill_state()
            self._panel.set_status(
                f"再次点击结束按钮以确认结束 {len(pids)} 个应用", "warning"
            )
            return

        if self._confirm_job is not None:
            try:
                self.after_cancel(self._confirm_job)
            except tk.TclError:
                pass
            self._confirm_job = None
        self._kill_phase = "working"
        self._fsm.set(OrbState.ACCELERATING)
        self._sync_kill_state()
        self._panel.set_status(f"正在结束 {len(pids)} 个应用…", "accent")
        threading.Thread(
            target=self._kill_worker, args=(pids,), daemon=True, name="purify-kill"
        ).start()

    def _on_confirm_timeout(self) -> None:
        self._confirm_job = None
        if self._kill_phase != "confirm":
            return
        self._kill_phase = "idle"
        self._sync_kill_state()
        if self._panel is not None:
            self._panel.set_status("已取消结束操作 · 未结束任何应用", "neutral")

    def _cancel_confirm(self) -> None:
        if self._confirm_job is not None:
            try:
                self.after_cancel(self._confirm_job)
            except tk.TclError:
                pass
            self._confirm_job = None
        if self._kill_phase == "confirm":
            self._kill_phase = "idle"
            self._sync_kill_state()

    def _kill_worker(self, pids: list[int]) -> None:
        try:
            killed, failed = kill_pids(pids)
        except Exception as exc:  # 扫描/权限等异常也要回传，绝不让按钮卡在“结束中”
            killed, failed = [], [("进程", str(exc))]
        self._queue.put(("killed", killed, failed))
        self._wake.set()

    def _on_killed(self, killed: list[str], failed: list[tuple[str, str]]) -> None:
        if self._closed:
            return
        self._kill_phase = "idle"
        self._selected.clear()
        if self._panel is not None:
            self._sync_kill_state()
        self._refresh_panel(force=bool(self._panel is not None and self._panel.is_visible))
        if failed:
            self._fsm.set(OrbState.ERROR)
            names = "、".join(name for name, _reason in failed[:3])
            message = (
                f"{len(failed)} 个未能结束（{names}）：权限不足时可右键 exe "
                "以管理员运行"
            )
            if self._panel is not None:
                self._panel.set_status(message, "warning")
            self._show_toast(f"{len(failed)} 个应用未能结束")
        else:
            message = f"已结束 {len(killed)} 个 · {datetime.now():%H:%M:%S}"
            if self._panel is not None:
                self._panel.set_status(message, "success")
            self._show_toast(f"已结束 {len(killed)} 个应用")
            if self._panel is not None and self._panel.wants_open:
                self._fsm.set(OrbState.EXPANDED)
            else:
                self._settle_ball_state()

    # ------------------------------------------------------------------
    # 开机自启 / 全屏避让 / 右键菜单
    # ------------------------------------------------------------------
    def _on_autostart_clicked(self, enabled: bool) -> None:
        self._apply_autostart(bool(enabled))

    def _on_menu_autostart(self) -> None:
        self._apply_autostart(bool(self._autostart_var.get()))

    def _apply_autostart(self, enabled: bool) -> None:
        try:
            if enabled:
                autostart.enable()
            else:
                autostart.disable()
        except OSError as exc:
            current = self._is_autostart_enabled()
            self._autostart_var.set(current)
            if self._panel is not None:
                self._panel.set_autostart(current)
                self._panel.set_status(f"自启设置失败：{exc}", "danger")
            self._show_toast("开机自启设置失败")
            return
        self._autostart_var.set(enabled)
        if self._panel is not None:
            self._panel.set_autostart(enabled)
        self._show_toast("已开启开机自启" if enabled else "已关闭开机自启")

    def _toggle_auto_hide(self) -> None:
        enabled = bool(self._auto_hide_var.get())
        self._settings.auto_hide_fullscreen = enabled
        self._settings_store.save(self._settings)
        if not enabled and self._hidden_for_fullscreen:
            self._restore_from_fullscreen()

    def _show_menu(self, event) -> None:
        self._cancel_tooltip_job()
        if self._tooltip is not None:
            self._tooltip.hide()
        self._menu_scale_var.set(self._scale)
        previous = getattr(self, "_menu", None)
        if previous is not None:
            try:
                previous.destroy()
            except tk.TclError:
                pass
        menu = tk.Menu(self, tearoff=0, font=self._fonts.body, **self._menu_cfg)
        menu.add_command(label="最小化到托盘", command=self.minimize_to_tray)
        menu.add_command(label="打开 / 收起面板", command=self._on_ball_click)
        size_menu = tk.Menu(
            menu, tearoff=0, font=self._fonts.body, **self._menu_cfg
        )
        for preset in SCALE_PRESETS:
            size_menu.add_radiobutton(
                label=f"{int(round(preset * 100))}%",
                variable=self._menu_scale_var,
                value=preset,
                command=lambda value=preset: self._set_scale(value),
            )
        menu.add_cascade(label="加速球大小（滚轮可调）", menu=size_menu)
        menu.add_checkbutton(
            label="开机自启",
            variable=self._autostart_var,
            command=self._on_menu_autostart,
        )
        menu.add_checkbutton(
            label="全屏应用时自动隐藏",
            variable=self._auto_hide_var,
            command=self._toggle_auto_hide,
        )
        menu.add_separator()
        menu.add_command(label="退出 Purify", command=self.quit_app)
        self._menu = menu  # 防止被 GC 提前回收
        self._size_menu = size_menu
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _restore_from_fullscreen(self) -> None:
        if self._minimized_to_tray:
            return
        if not self._hidden_for_fullscreen:
            return
        self._hidden_for_fullscreen = False
        try:
            self.deiconify()
            self._apply_ball_geometry(self._ball_x, self._ball_y)
            self.lift()
        except tk.TclError:
            pass

    def _fullscreen_tick(self) -> None:
        if self._closed:
            return
        try:
            covered = False
            if not self._minimized_to_tray and self._settings.auto_hide_fullscreen:
                covered = window.foreground_covers_monitor()
            if covered:
                if self._panel is not None and self._panel.wants_open:
                    self._close_panel_now()
                if (
                    not self._hidden_for_fullscreen
                    and self._drag is not None
                    and self._drag.state == "idle"
                    and self.state() == "normal"
                ):
                    self._cancel_tooltip_job()
                    if self._tooltip is not None:
                        self._tooltip.hide()
                    if self._toast is not None:
                        self._toast.hide()
                    self.withdraw()
                    self._hidden_for_fullscreen = True
            elif self._hidden_for_fullscreen and not self._minimized_to_tray:
                self._restore_from_fullscreen()
        except Exception:
            pass
        if not self._closed:
            if self._fullscreen_job is not None:
                try:
                    self.after_cancel(self._fullscreen_job)
                except tk.TclError:
                    pass
            self._fullscreen_job = self.after(
                TIMING["fullscreen_poll"], self._fullscreen_tick
            )

    # ------------------------------------------------------------------
    # 最小化到系统托盘（集成自主工作树 45872f6 的托盘能力）
    # ------------------------------------------------------------------
    def _enqueue_tray_restore(self) -> None:
        """托盘 WndProc 只入线程安全队列，不直接调用任何 Tk API。

        从 Win32 窗口过程里重入 Tcl/Tk 会破坏 Tk 的消息泵状态（曾导致
        GIL/Python 线程状态致命错误）；改由 Tk 的 after 轮询统一消费事件。
        """
        try:
            self._tray_events.put("restore")
        except Exception:
            pass

    def _enqueue_tray_quit(self) -> None:
        try:
            self._tray_events.put("quit")
        except Exception:
            pass

    def _start_tray_poll(self) -> None:
        if self._tray_poll_job is None and not self._closed:
            self._tray_poll_job = self.after(
                TIMING["tray_poll_ms"], self._tray_poll
            )

    def _stop_tray_poll(self) -> None:
        if self._tray_poll_job is not None:
            try:
                self.after_cancel(self._tray_poll_job)
            except tk.TclError:
                pass
            self._tray_poll_job = None

    def _tray_poll(self) -> None:
        self._tray_poll_job = None
        if self._closed:
            return
        while True:
            try:
                action = self._tray_events.get_nowait()
            except queue.Empty:
                break
            if action == "restore":
                self.restore_from_tray()
            elif action == "quit":
                self.quit_app()
                return
        if self._minimized_to_tray and not self._closed:
            self._start_tray_poll()

    def minimize_to_tray(self) -> None:
        """球和面板全部藏起来，只在通知区留一个圆脸图标。"""
        if self._closed or self._minimized_to_tray or self._hidden_for_fullscreen:
            return
        if self._tray is None and not self._tray_failed:
            try:
                self._tray = tray.TrayIcon(
                    self,
                    "Purify 加速球",
                    on_restore=self._enqueue_tray_restore,
                    on_quit=self._enqueue_tray_quit,
                )
            except Exception:
                self._tray = None
                self._tray_failed = True
        if self._tray is None or not self._tray.show():
            # 托盘没立起来绝不藏球，否则程序从此摸不着。
            self._show_toast("系统托盘不可用，无法最小化")
            return
        self._cancel_tooltip_job()
        if self._tooltip is not None:
            self._tooltip.hide()
        if self._toast is not None:
            self._toast.hide()
        self._close_panel_now()
        self.withdraw()
        self._minimized_to_tray = True
        self._start_tray_poll()

    def restore_from_tray(self) -> None:
        if self._closed or not self._minimized_to_tray:
            return
        self._stop_tray_poll()
        if self._tray is not None:
            self._tray.hide()
        self._minimized_to_tray = False
        try:
            self.deiconify()
            self._apply_ball_geometry(self._ball_x, self._ball_y)
            self.lift()
        except tk.TclError:
            pass
        self._settle_ball_state()

    # ------------------------------------------------------------------
    # 后台扫描 + 主线程轮询
    # ------------------------------------------------------------------
    def _start_worker(self) -> None:
        self._stop.clear()
        threading.Thread(
            target=self._scan_loop, daemon=True, name="purify-scan"
        ).start()

    def _scan_loop(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                apps = scan_user_apps()
            except Exception:
                apps = []
            if self._stop.is_set():
                break
            self._queue.put(("scan", apps))
            elapsed = time.monotonic() - started
            self._wake.wait(timeout=max(0.5, SCAN_INTERVAL_S - elapsed))
            self._wake.clear()

    def _poll(self) -> None:
        if self._closed:
            return
        try:
            while True:
                kind, *payload = self._queue.get_nowait()
                if kind == "scan":
                    self._on_scan(payload[0])
                elif kind == "killed":
                    self._on_killed(payload[0], payload[1])
        except queue.Empty:
            pass
        except Exception:
            pass
        if not self._closed:
            if self._poll_job is not None:
                try:
                    self.after_cancel(self._poll_job)
                except tk.TclError:
                    pass
            self._poll_job = self.after(TIMING["poll_ms"], self._poll)

    def _on_scan(self, apps: list[dict]) -> None:
        if self._closed:
            return
        previous_selected = set(self._selected)
        self._apps = apps
        alive = {a["pid"] for a in apps}
        self._selected &= alive
        if self._kill_phase == "confirm" and self._selected != previous_selected:
            self._cancel_confirm()
        self._last_scan_time = datetime.now()
        apps_mb = sum(float(a.get("memory_mb", 0.0)) for a in apps)
        self._apps_mb = apps_mb
        pct = apps_mb / self._total_ram_mb * 100.0 if self._total_ram_mb > 0 else 0.0
        self._pct_num.set(pct)
        self._count_num.set(len(apps))
        self._summary_num.set(apps_mb)
        if self._panel is not None and (self._panel.wants_open or self._panel.is_visible):
            self._refresh_panel()
            self._update_panel_chrome(status=True)

    # ------------------------------------------------------------------
    # 退出
    # ------------------------------------------------------------------
    def quit_app(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._wake.set()
        try:
            self._save_settings()
        except Exception:
            pass
        for job_attr in (
            "_poll_job",
            "_fullscreen_job",
            "_tooltip_job",
            "_panel_focus_job",
            "_confirm_job",
            "_tray_poll_job",
        ):
            job = getattr(self, job_attr, None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, job_attr, None)
        if self._tray is not None:
            try:
                self._tray.destroy()
            except Exception:
                pass
            self._tray = None
        self._minimized_to_tray = False
        self._teardown_ui()
        try:
            self._scheduler.cancel_all()
        except Exception:
            pass
        try:
            self.destroy()
        except tk.TclError:
            pass
