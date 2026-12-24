"""Purify 交互/动效回归测试（纯进程内 Tk 事件，无真实鼠标/键盘/进程/注册表操作）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest import mock

import purify.app as appmod
from purify.config import SettingsStore
from purify.motion import EFFECTS, SPRINGS, TIMING, MotionPreferences
from purify.state import OrbState, VALID_TRANSITIONS
from purify.theme import PANEL_GAP, get_palette
from purify.geometry import Rect

try:
    _probe = tk.Tk()
    _probe.withdraw()
    _probe.update_idletasks()
    _probe.update()
    _probe.destroy()
    TK_AVAILABLE = True
except tk.TclError:
    TK_AVAILABLE = False


APP_SOURCE_FILES = [
    Path("purify/app.py"),
    Path("purify/panel.py"),
    Path("purify/state.py"),
    Path("purify/components/orb.py"),
    Path("purify/components/drag.py"),
    Path("purify/components/feedback.py"),
    Path("purify/components/morph.py"),
    Path("purify/components/number.py"),
    Path("purify/components/petals.py"),
]

FAKE_APPS = [
    {
        "pid": 9_001_001,
        "name": "notepad.exe",
        "display": "记事本",
        "path": "C:/Windows/System32/notepad.exe",
        "memory_mb": 12.5,
        "start_time": "01-01 10:00",
    },
    {
        "pid": 9_001_002,
        "name": "demo.exe",
        "display": "演示应用 Demo",
        "path": "C:/Demo/demo.exe",
        "memory_mb": 256.0,
        "start_time": "01-01 10:01",
    },
    {
        "pid": 9_001_003,
        "name": "chat.exe",
        "display": "聊天工具",
        "path": "C:/Chat/chat.exe",
        "memory_mb": 48.0,
        "start_time": "01-01 10:02",
    },
]


@unittest.skipUnless(TK_AVAILABLE, "Tk 不可用")
class UiRegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="purify_ui_test_")
        self.store = SettingsStore(Path(self._tmp.name) / "settings.json")
        self._old_reduced = os.environ.pop("PURIFY_REDUCED_MOTION", None)
        self._autostart_patch = mock.patch.object(
            appmod.autostart, "is_enabled", return_value=False
        )
        self._autostart_patch.start()
        self.apps: list[appmod.PurifyApp] = []

    def tearDown(self):
        for app in reversed(self.apps):
            try:
                app.quit_app()
            except Exception:
                pass
        self._autostart_patch.stop()
        if self._old_reduced is None:
            os.environ.pop("PURIFY_REDUCED_MOTION", None)
        else:
            os.environ["PURIFY_REDUCED_MOTION"] = self._old_reduced
        self._tmp.cleanup()

    # -- helpers ----------------------------------------------------------
    def make_app(self) -> appmod.PurifyApp:
        app = appmod.PurifyApp(start_worker=False, settings_store=self.store)
        self.apps.append(app)
        app.update()
        return app

    def pump(self, app, ms: float) -> None:
        end = time.perf_counter() + ms / 1000.0
        while time.perf_counter() < end:
            app.update()
            time.sleep(0.002)

    def wait_until(self, app, predicate, timeout: float = 0.8) -> bool:
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            app.update()
            if predicate():
                return True
            time.sleep(0.003)
        return bool(predicate())

    def inject_apps(self, app, apps=None) -> None:
        app._on_scan(list(FAKE_APPS if apps is None else apps))
        self.pump(app, 260)  # 让数字过渡收敛，避免影响 active_jobs 断言

    def fake_event(self, x: int, y: int, delta: int = 0):
        return SimpleNamespace(
            x_root=x, y_root=y, x=x, y=y, delta=delta
        )

    def click_ball_by_event(self, app) -> tuple[int, int, int]:
        orb = app._orb
        size = app._ball_size
        cx = app._ball_x + size // 2
        cy = app._ball_y + size // 2
        orb.event_generate(
            "<ButtonPress-1>", x=size // 2, y=size // 2,
            rootx=cx, rooty=cy, when="now",
        )
        app.update()
        time.sleep(0.018)
        orb.event_generate(
            "<ButtonRelease-1>", x=size // 2, y=size // 2,
            rootx=cx, rooty=cy, when="now",
        )
        app.update()
        return cx, cy, size

    def open_panel(self, app):
        app._on_ball_click()
        self.assertTrue(
            self.wait_until(
                app,
                lambda: app._panel.wants_open
                and app._panel.is_visible
                and app._fsm.state == OrbState.EXPANDED
                and app._panel.morph.opacity >= 0.999,
                0.7,
            )
        )
        self.pump(app, 40)

    # -- hover / click / morph -------------------------------------------
    def test_01_hover_responds_immediately_then_settles(self):
        app = self.make_app()
        self.inject_apps(app)
        orb = app._orb
        orb.event_generate("<Enter>", when="now")
        # 事件分发后立即已有非零反馈，不需要等第一帧调度
        self.assertGreater(orb.presence, 0.0)
        self.assertGreaterEqual(orb.presence, 0.12 - 1e-6)
        self.assertEqual(orb.itemcget(orb._ring_id, "state"), "normal")
        self.assertEqual(app._fsm.state, OrbState.HOVER)
        self.assertTrue(
            self.wait_until(app, lambda: orb._hover_spring.settled, 0.6)
        )
        self.assertGreaterEqual(orb.presence, 0.99)
        self.assertEqual(orb._art_index, len(orb._art) - 1)
        orb.event_generate("<Leave>", when="now")
        app.update()
        self.assertTrue(
            self.wait_until(app, lambda: orb.presence <= 0.01 and orb._hover_spring.settled, 0.7)
        )
        self.assertEqual(app._fsm.state, OrbState.IDLE)

    def test_02_click_opens_panel_without_waiting_for_animation(self):
        app = self.make_app()
        self.inject_apps(app)
        self.click_ball_by_event(app)
        # 按下→抬起完成点击后，面板已 deiconify，不被动画锁住
        self.assertTrue(app._panel.wants_open)
        self.assertTrue(app._panel.is_visible)
        self.assertIn(app._fsm.state, (OrbState.EXPANDING, OrbState.EXPANDED))
        start = time.perf_counter()
        self.assertTrue(
            self.wait_until(
                app,
                lambda: app._panel.morph.opacity >= 0.999
                and app._panel.is_visible
                and app._fsm.state == OrbState.EXPANDED,
                0.7,
            )
        )
        elapsed_ms = (time.perf_counter() - start) * 1000
        self.assertLess(elapsed_ms, 650, f"panel take too long: {elapsed_ms:.0f}ms")
        self.assertEqual(app._fsm.state, OrbState.EXPANDED)
        target, _origin = app._panel_geometry()
        self.assertEqual(
            (app._panel.winfo_x(), app._panel.winfo_y()), target
        )
        self.assertTrue(self.wait_until(app, lambda: app._scheduler.active_count == 0, 0.5))

    def test_03_rapid_open_close_reopen_is_interruptible_and_idles_clean(self):
        app = self.make_app()
        self.inject_apps(app)
        app._on_ball_click()  # open
        app.update()
        self.assertTrue(app._panel.wants_open)
        self.assertTrue(self.wait_until(app, lambda: app._panel.morph.opacity >= 0.5, 0.3))

        app._on_ball_click()  # close mid-open
        app.update()
        self.assertFalse(app._panel.wants_open)
        self.assertTrue(app._panel.is_visible)
        self.assertGreater(app._panel.morph.opacity, 0.0)

        self.pump(app, 50)
        app._on_ball_click()  # reopen mid-close
        app.update()
        self.assertTrue(app._panel.wants_open)

        self.pump(app, 70)
        app._on_ball_click()  # close mid-reopen
        app.update()
        self.assertFalse(app._panel.wants_open)

        self.assertTrue(
            self.wait_until(
                app,
                lambda: not app._panel.is_visible and not app._panel.wants_open,
                0.7,
            )
        )
        self.assertFalse(app._panel.winfo_viewable())
        self.assertEqual(app._panel.morph.opacity, 0.0)
        self.assertTrue(self.wait_until(app, lambda: app._scheduler.active_count == 0, 0.4))
        self.assertFalse(app._scheduler.ticker_scheduled)

    def test_04_reduced_motion_switches_instantly(self):
        os.environ["PURIFY_REDUCED_MOTION"] = "1"
        app = self.make_app()
        self.inject_apps(app)
        self.assertTrue(app._reduced)
        orb = app._orb
        orb.event_generate("<Enter>", when="now")
        app.update()
        self.assertEqual(orb.presence, 1.0)
        self.assertEqual(orb._art_index, len(orb._art) - 1)
        self.assertEqual(app._fsm.state, OrbState.HOVER)
        self.assertEqual(app._scheduler.active_count, 0)

        self.click_ball_by_event(app)
        app.update()
        self.assertTrue(app._panel.wants_open)
        self.assertTrue(app._panel.is_visible)
        self.assertEqual(app._panel.morph.opacity, 1.0)
        self.assertEqual(app._fsm.state, OrbState.EXPANDED)
        self.assertEqual(app._scheduler.active_count, 0)

        app._on_ball_click()
        app.update()
        self.assertFalse(app._panel.wants_open)
        self.assertFalse(app._panel.is_visible)
        self.assertEqual(app._panel.morph.opacity, 0.0)
        self.assertEqual(app._scheduler.active_count, 0)

    # -- scaling / layout ------------------------------------------------
    def test_05_wheel_scales_in_presets_and_persists(self):
        app = self.make_app()
        self.inject_apps(app)
        self.assertEqual(app._scale, 1.0)
        size_100 = app._ball_size
        width_100, height_100 = app._panel.width_px, app._panel.height_px
        cx = app._ball_x + app._ball_size // 2
        cy = app._ball_y + app._ball_size // 2

        app._on_ball_wheel(self.fake_event(cx, cy, delta=120))
        app.update()
        self.assertEqual(app._scale, 1.25)
        self.assertGreater(app._ball_size, size_100)
        self.assertEqual(app._toast.is_visible, True)
        self.assertIn("125%", app._toast._text)
        # 面板尺寸属于 DPI 逻辑，不随用户档位反复 resize
        self.assertEqual((app._panel.width_px, app._panel.height_px), (width_100, height_100))
        # 缩放会重建球，不改变环境/面板的既有状态
        self.assertEqual(app._panel.wants_open, False)
        self.assertEqual(len(app._apps), len(FAKE_APPS))

        for _ in range(3):
            cx = app._ball_x + app._ball_size // 2
            cy = app._ball_y + app._ball_size // 2
            app._on_ball_wheel(self.fake_event(cx, cy, delta=120))
            app.update()
        self.assertEqual(app._scale, 1.5)
        size_150 = app._ball_size
        app._on_ball_wheel(self.fake_event(cx, cy, delta=120))
        app.update()
        self.assertEqual(app._scale, 1.5)
        self.assertEqual(app._ball_size, size_150)

        for _ in range(8):
            cx = app._ball_x + app._ball_size // 2
            cy = app._ball_y + app._ball_size // 2
            app._on_ball_wheel(self.fake_event(cx, cy, delta=-120))
            app.update()
        self.assertEqual(app._scale, 0.75)
        self.assertLess(app._ball_size, size_100)

        saved = json.loads(self.store.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["scale"], 0.75)
        # 缩放后仍可立即点击打开面板并完整显示
        self.click_ball_by_event(app)
        app.update()
        self.assertTrue(app._panel.wants_open)
        self.assertTrue(
            self.wait_until(
                app,
                lambda: app._panel.morph.opacity >= 0.99
                and app._fsm.state == OrbState.EXPANDED,
                0.8,
            )
        )
        self.assertEqual(app._fsm.state, OrbState.EXPANDED)

    def test_06_select_all_button_sits_left_of_kill_button(self):
        app = self.make_app()
        app._on_scan(list(FAKE_APPS))
        self.open_panel(app)
        panel = app._panel
        select_btn = panel._select_all_btn
        kill_btn = panel._kill_btn
        self.assertIs(select_btn.master, kill_btn.master)
        select_right = select_btn.winfo_x() + select_btn.winfo_width()
        self.assertLess(select_right, kill_btn.winfo_x())
        self.assertLessEqual(kill_btn.winfo_x() - select_right, 24)

    def test_07_selection_select_all_and_filter_semantics(self):
        app = self.make_app()
        app._on_scan(list(FAKE_APPS))
        self.open_panel(app)
        panel = app._panel
        p1, p2, p3 = (a["pid"] for a in FAKE_APPS)
        self.assertEqual(panel._order, [p1, p2, p3])

        # 单行切换
        app._on_toggle_pid(p1)
        self.assertEqual(app._selected, {p1})
        self.assertEqual(panel._kill_btn.cget("text"), "结束所选 (1)")
        self.assertEqual(panel._select_all_btn.cget("text"), "全选")

        # 全选 / 再点取消全选
        panel._select_all_clicked()
        self.assertEqual(app._selected, {p1, p2, p3})
        self.assertEqual(panel._select_all_btn.cget("text"), "取消全选")
        self.assertEqual(panel._kill_btn.cget("text"), "结束所选 (3)")
        panel._select_all_clicked()
        self.assertEqual(app._selected, set())

        # 过滤后只对可见项全选
        panel.search_var.set("demo")
        app.update()
        self.assertEqual(app._filter_text, "demo")
        self.assertEqual(panel._order, [p2])
        panel._select_all_clicked()
        self.assertEqual(app._selected, {p2})
        self.assertEqual(panel._kill_btn.cget("text"), "结束所选 (1)")

        # 按 PID 过滤
        panel.search_var.set(str(p3))
        app.update()
        self.assertEqual(panel._order, [p3])

        # 清空过滤：选择保留，可见项恢复
        panel.clear_filter()
        app.update()
        self.assertEqual(app._filter_text, "")
        self.assertEqual(panel._order, [p1, p2, p3])
        self.assertEqual(app._selected, {p2})
        panel._select_all_clicked()
        self.assertEqual(app._selected, {p1, p2, p3})

    # -- kill confirmation / feedback (never touches real processes) -----
    def test_08_kill_requires_second_click_and_timeout_cancels(self):
        app = self.make_app()
        app._on_scan(list(FAKE_APPS))
        self.open_panel(app)
        app._on_toggle_pid(FAKE_APPS[0]["pid"])
        panel = app._panel

        app._on_kill_clicked()
        self.assertEqual(app._kill_phase, "confirm")
        self.assertEqual(panel._kill_btn.cget("text"), "再点一次确认 (1)")
        self.assertIn("再次点击", panel._status._label.cget("text"))
        self.assertIsNotNone(app._confirm_job)
        # 确认超时：不结束任何进程
        app.after_cancel(app._confirm_job)
        app._confirm_job = None
        app._on_confirm_timeout()
        self.assertEqual(app._kill_phase, "idle")
        self.assertEqual(panel._kill_btn.cget("text"), "结束所选 (1)")
        self.assertIn("已取消", panel._status._label.cget("text"))
        self.assertEqual(app._selected, {FAKE_APPS[0]["pid"]})

    def test_09_working_success_and_error_feedback_are_explicit(self):
        app = self.make_app()
        app._on_scan(list(FAKE_APPS))
        self.open_panel(app)
        p1 = FAKE_APPS[0]["pid"]
        app._on_toggle_pid(p1)
        panel = app._panel

        def deliver(killed, failed):
            app._queue.put(("killed", killed, failed))

        with mock.patch.object(app, "_kill_worker", side_effect=lambda pids: deliver(["notepad.exe"], [])):
            app._on_kill_clicked()
            app._on_kill_clicked()
            self.assertEqual(app._kill_phase, "working")
            self.assertEqual(app._fsm.state, OrbState.ACCELERATING)
            self.assertEqual(panel._kill_btn.cget("text"), "正在结束…")
            self.assertEqual(str(panel._kill_btn.cget("state")), "disabled")
            # 等待 stub worker 入队，再在主线程 drain（不启动真实 worker）
            self.assertTrue(
                self.wait_until(app, lambda: not app._queue.empty(), 0.4)
            )
            app._poll()
            app.update()
        self.assertEqual(app._kill_phase, "idle")
        self.assertEqual(app._selected, set())
        self.assertIn("已结束 1 个", panel._status._label.cget("text"))
        self.assertEqual(app._fsm.state, OrbState.EXPANDED)
        self.assertEqual(panel._kill_btn.cget("text"), "结束所选 (0)")

        # 失败分支：明确 warning 文案 + error 状态 + 按钮恢复
        app._on_toggle_pid(FAKE_APPS[1]["pid"])
        with mock.patch.object(app, "_kill_worker", side_effect=lambda pids: deliver([], [("demo.exe", "权限不足")])):
            app._on_kill_clicked()
            app._on_kill_clicked()
            self.assertTrue(self.wait_until(app, lambda: not app._queue.empty(), 0.4))
            app._poll()
            app.update()
        self.assertEqual(app._kill_phase, "idle")
        self.assertEqual(app._fsm.state, OrbState.ERROR)
        self.assertIn("未能结束", panel._status._label.cget("text"))
        self.assertEqual(panel._kill_btn.cget("text"), "结束所选 (0)")

    # -- fullscreen / accessibility / static guardrails -------------------
    def test_10_fullscreen_auto_hide_and_restore(self):
        app = self.make_app()
        self.inject_apps(app)
        with mock.patch.object(appmod.window, "foreground_covers_monitor", return_value=True):
            app._fullscreen_tick()
            app.update()
            self.assertEqual(app.state(), "withdrawn")
            self.assertTrue(app._hidden_for_fullscreen)
        with mock.patch.object(appmod.window, "foreground_covers_monitor", return_value=False):
            app._fullscreen_tick()
            app.update()
            self.assertEqual(app.state(), "normal")
            self.assertFalse(app._hidden_for_fullscreen)

    def test_11_high_contrast_preferences_swap_palette_and_fonts(self):
        prefs = MotionPreferences(reduced_motion=False, high_contrast=True)
        with mock.patch.object(appmod, "detect_preferences", return_value=prefs):
            app = self.make_app()
        self.assertEqual(app._palette, get_palette(True))
        self.assertEqual(app._palette.border, "#000000")
        self.assertEqual(app._palette.text, "#000000")
        self.assertEqual(app._fonts.body.cget("weight"), "bold")
        self.open_panel(app)
        self.assertTrue(app._panel.is_visible)

    def test_12_dpi_scale_rebuild_preserves_state_and_restores(self):
        app = self.make_app()
        self.inject_apps(app)
        before_scale = app._scale
        before_pct = app._pct_num.text
        before_count = app._count_num.text
        old_ball = app._orb
        app._apply_dpi_scale(1.0)
        app.update()
        self.assertEqual(app._dpi_scale, 1.0)
        self.assertIsNot(app._orb, old_ball)
        self.assertIsNotNone(app._panel)
        self.assertEqual(app._pct_num.text, before_pct)
        self.assertEqual(app._count_num.text, before_count)
        self.assertEqual(app._scale, before_scale)
        # 重建后的面板仍可交互
        self.click_ball_by_event(app)
        app.update()
        self.assertTrue(app._panel.wants_open)
        self.assertTrue(
            self.wait_until(
                app,
                lambda: app._panel.morph.opacity >= 0.99
                and app._fsm.state == OrbState.EXPANDED,
                0.7,
            )
        )
        self.assertEqual(app._fsm.state, OrbState.EXPANDED)

    def test_13_motion_tokens_and_static_redlines(self):
        # 动效预算
        self.assertGreaterEqual(EFFECTS["panel"].duration_ms, 180)
        self.assertLessEqual(EFFECTS["panel"].duration_ms, 320)
        self.assertGreaterEqual(EFFECTS["snap"].duration_ms, 150)
        self.assertLessEqual(EFFECTS["snap"].duration_ms, 250)
        self.assertGreaterEqual(EFFECTS["stagger"].duration_ms, 25)
        self.assertLessEqual(EFFECTS["stagger"].duration_ms, 40)
        for name in ("snappy", "standard", "bouncy"):
            self.assertIn(name, SPRINGS)
        self.assertIn("drag_threshold", TIMING)

        # 状态机覆盖需求中的全部状态
        required = {
            "idle", "hover", "pressed", "dragging", "snapping",
            "expanding", "expanded", "accelerating", "error",
        }
        self.assertEqual({s.value for s in OrbState}, required)
        self.assertEqual(set(VALID_TRANSITIONS), set(OrbState))

        # 业务层不得出现散落时长/缓动/布局动画
        root = Path(__file__).resolve().parent.parent
        for rel in APP_SOURCE_FILES:
            text = (root / rel).read_text(encoding="utf-8")
            with self.subTest(file=str(rel)):
                self.assertNotRegex(text, r"after\(\s*\d")
                self.assertNotRegex(text, r"\bsleep\s*\(")
                self.assertNotIn("transition: all", text)
                self.assertNotIn("backdrop-filter", text)
                self.assertNotIn("SendInput", text)
                self.assertNotIn("SetCursorPos", text)
                self.assertNotIn("mouse_event", text)
        # 动画窗口只移动位置（"+x+y"），不在每帧改变尺寸
        morph_text = (root / "purify/components/morph.py").read_text(encoding="utf-8")
        self.assertNotIn("geometry(f\"{", morph_text)
        self.assertNotIn("width=", morph_text)

        # 标准配色关键前景/背景对比度 ≥ 4.5（WCAG AA）
        palette = get_palette(False)

        def luminance(color: str) -> float:
            raw = color.lstrip("#")
            channels = [int(raw[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
            linear = [
                c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
                for c in channels
            ]
            return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

        def contrast(a: str, b: str) -> float:
            la, lb = luminance(a), luminance(b)
            high, low = max(la, lb), min(la, lb)
            return (high + 0.05) / (low + 0.05)

        for fg, bg in [
            (palette.accent, palette.surface),
            (palette.on_accent, palette.accent),
            (palette.on_accent, palette.danger),
            (palette.danger, palette.surface),
            (palette.success, palette.surface),
            (palette.warning, palette.surface),
            (palette.text_dim, palette.surface),
            (palette.text_dim, palette.selected),
            (palette.pill_text, palette.pill_bg),
        ]:
            with self.subTest(fg=fg, bg=bg):
                self.assertGreaterEqual(contrast(fg, bg), 4.5)

    def test_14_drag_one_to_one_then_velocity_snap_and_interrupt(self):
        app = self.make_app()
        self.inject_apps(app)
        app._move_ball(600, 400)
        app.update()
        size = app._ball_size
        # 抓取点为球心；拖到 +225,+50 后，窗口应 1:1 跟随（未吸附前）
        px0, py0 = 600 + size // 2, 400 + size // 2
        app._on_ball_press(self.fake_event(px0, py0))
        for i in range(1, 5):
            app._on_ball_motion(
                self.fake_event(px0 + 225 * i / 4, py0 + 50 * i / 4)
            )
            self.pump(app, 14)
        self.assertEqual(app._drag.state, "dragging")
        self.assertEqual(app._fsm.state, OrbState.DRAGGING)
        self.assertEqual((app._ball_x, app._ball_y), (825, 450))
        # 停住再松手：速度归零，应吸附到最近左边缘
        self.pump(app, 220)
        app._on_ball_release(self.fake_event(px0 + 225, py0 + 50))
        self.assertEqual(app._drag.state, "snapping")
        self.assertEqual(app._fsm.state, OrbState.SNAPPING)
        self.assertTrue(
            self.wait_until(app, lambda: app._drag.state == "idle" and app._scheduler.active_count == 0, 0.8)
        )
        margin = int(round(16 * app._dpi_scale))
        monitor = app._monitor_for_point(app._ball_x + size / 2, app._ball_y + size / 2)
        self.assertEqual(app._ball_x, int(round(monitor.left + margin)))
        self.assertEqual(app._ball_y, 450)

        # 快速向右甩：速度应决定吸附到右边缘
        app._move_ball(500, 350)
        app.update()
        px0, py0 = 500 + size // 2, 350 + size // 2
        app._on_ball_press(self.fake_event(px0, py0))
        for i in range(1, 6):
            app._on_ball_motion(self.fake_event(px0 + 420 * i / 5, py0))
            self.pump(app, 8)
        app._on_ball_release(self.fake_event(px0 + 420, py0))
        self.assertEqual(app._drag.state, "snapping")
        # 吸附过程中按下：立即中断并从当前位置接管
        self.pump(app, 45)
        mid_x, mid_y = app._ball_x, app._ball_y
        app._on_ball_press(self.fake_event(mid_x + size // 2, mid_y + size // 2))
        self.assertEqual(app._drag.state, "pressed")
        self.assertFalse(app._drag.is_snapping)
        self.assertEqual((app._ball_x, app._ball_y), (mid_x, mid_y))
        # 小幅移动后松开，避免选中真实进程；只验证控制器能再次落位
        app._on_ball_motion(self.fake_event(mid_x + size // 2 + 60, mid_y + size // 2))
        self.pump(app, 20)
        app._on_ball_release(self.fake_event(mid_x + size // 2 + 60, mid_y + size // 2))
        self.assertTrue(
            self.wait_until(app, lambda: app._drag.state == "idle" and app._scheduler.active_count == 0, 0.8)
        )
        self.assertIn(app._fsm.state, (OrbState.IDLE, OrbState.HOVER))
        self.assertTrue(app._panel.wants_open is False)

    def test_15_panel_fits_short_work_area_without_losing_footer(self):
        app = self.make_app()
        app._on_scan(list(FAKE_APPS))
        short_monitor = Rect(0, 0, 1366, 768)
        margin = int(round(PANEL_GAP * app._dpi_scale))
        with mock.patch.object(app, "_monitor_for_point", return_value=short_monitor):
            target, _origin = app._panel_geometry()
        self.assertLessEqual(
            app._panel.height_px, short_monitor.height - 2 * margin
        )
        self.assertLessEqual(
            target[1] + app._panel.height_px,
            int(short_monitor.bottom) - margin,
        )
        self.assertGreaterEqual(
            app._panel.height_px,
            int(round(420 * app._dpi_scale)),
        )

    def test_16_fallback_ball_without_art_uses_light_text(self):
        with mock.patch("purify.components.orb.ballart.build", return_value=([], [])):
            app = self.make_app()
        orb = app._orb
        self.assertEqual(orb._art, [])
        for item_id in (orb._title_id, orb._pct_id, orb._mem_id):
            self.assertEqual(orb.itemcget(item_id, "fill"), app._palette.toast_fg)
        # 降级球同样可悬停响应
        orb.event_generate("<Enter>", when="now")
        app.update()
        self.assertGreater(orb.presence, 0.0)

    def test_17_petals_are_background_only_and_stop_when_panel_closes(self):
        from purify.theme import AMBIENT_COUNT, PETAL_COUNT, SNOW_COUNT

        app = self.make_app()
        app._on_scan(list(FAKE_APPS))
        self.open_panel(app)
        panel = app._panel
        petals = panel._petals
        self.assertTrue(petals.running)
        self.assertTrue(petals.has_timer)
        self.assertEqual(len(petals._particles), AMBIENT_COUNT)
        self.assertEqual(len(petals._items), SNOW_COUNT * 6 + PETAL_COUNT)
        all_items = panel.canvas.find_all()
        # 飞雪/落花先于行内容创建 → 位于行背景/文字下层；Canvas 绑定使用坐标命中，
        # 不会因装饰 item 拦截点击/悬停。
        for item in petals._items:
            self.assertIn(panel.canvas.type(item), ("line", "polygon"))
            self.assertIn("ambient", panel.canvas.gettags(item))
        kinds = {p["kind"] for p in petals._particles}
        self.assertEqual(kinds, {"snow", "petal"})
        first_row_bg = panel._row_items[FAKE_APPS[0]["pid"]]["bg"]
        self.assertLess(all_items.index(petals._items[0]), all_items.index(first_row_bg))
        before = [tuple(panel.canvas.coords(i)) for i in petals._items[:2]]
        self.pump(app, 140)
        after = [tuple(panel.canvas.coords(i)) for i in petals._items[:2]]
        self.assertNotEqual(before, after)
        # 行交互仍正常（花瓣只是背景）
        app._on_toggle_pid(FAKE_APPS[0]["pid"])
        self.assertEqual(app._selected, {FAKE_APPS[0]["pid"]})
        # 收起即停止落花定时器，不影响 scheduler 空闲断言
        app._on_ball_click()
        app.update()
        self.assertFalse(petals.running)
        self.assertFalse(petals.has_timer)
        self.assertTrue(
            self.wait_until(
                app,
                lambda: not panel.is_visible and app._scheduler.active_count == 0,
                0.7,
            )
        )
        self.assertFalse(app._scheduler.ticker_scheduled)

    def test_18_petals_respect_reduced_motion_and_high_contrast(self):
        # 减弱动态效果：保留静态落花，不挂任何持续定时器
        os.environ["PURIFY_REDUCED_MOTION"] = "1"
        app = self.make_app()
        app._on_scan(list(FAKE_APPS))
        self.open_panel(app)
        self.assertTrue(app._reduced)
        self.assertTrue(app._panel._petals.running)
        self.assertFalse(app._panel._petals.has_timer)
        self.assertEqual(len(app._panel._petals._particles), 7)
        app.quit_app()

        # 高对比度：不绘制装饰落花
        os.environ.pop("PURIFY_REDUCED_MOTION", None)
        prefs = MotionPreferences(reduced_motion=False, high_contrast=True)
        with mock.patch.object(appmod, "detect_preferences", return_value=prefs):
            app2 = self.make_app()
        app2._on_scan(list(FAKE_APPS))
        self.open_panel(app2)
        self.assertEqual(app2._panel._petals._particles, [])
        self.assertEqual(app2._panel._petals._items, [])
        self.assertFalse(app2._panel._petals.has_timer)

    def test_19_minimize_to_tray_restore_quit_and_failure_guard(self):
        created = []

        class FakeTray:
            allow_show = True

            def __init__(self, window, tooltip, on_restore, on_quit):
                self.window = window
                self.tooltip = tooltip
                self.on_restore = on_restore
                self.on_quit = on_quit
                self.shown = False
                self.added = False
                self.hidden = 0
                self.destroyed = False
                created.append(self)

            def show(self):
                if not FakeTray.allow_show:
                    return False
                self.shown = True
                self.added = True
                return True

            def hide(self):
                self.hidden += 1
                self.added = False

            def destroy(self):
                self.destroyed = True

        with mock.patch.object(appmod.tray, "TrayIcon", FakeTray):
            app = self.make_app()
            self.inject_apps(app)
            self.open_panel(app)
            self.assertTrue(app._panel.is_visible)
            # 面板右上角 ✕ = 关闭到托盘
            app._panel._close_clicked()
            app.update()
            self.assertEqual(app.state(), "withdrawn")
            self.assertTrue(app._minimized_to_tray)
            self.assertTrue(created and created[-1].shown)
            self.assertFalse(app._panel.wants_open)
            self.assertFalse(app._panel.is_visible)

            # 托盘左键 -> 恢复窗口和位置，但不自动重新展开面板
            created[-1].on_restore()
            app._stop_tray_poll()
            app._tray_poll()
            app.update()
            self.assertEqual(app.state(), "normal")
            self.assertFalse(app._minimized_to_tray)
            self.assertGreaterEqual(created[-1].hidden, 1)
            self.assertTrue(app.winfo_viewable())
            self.assertEqual((app.winfo_x(), app.winfo_y()), (app._ball_x, app._ball_y))
            self.assertFalse(app._panel.wants_open)

            # Esc 仍然只是收起看板，球留在桌面，不进托盘
            app._on_ball_click()
            self.assertTrue(
                self.wait_until(
                    app,
                    lambda: app._panel.wants_open
                    and app._fsm.state == OrbState.EXPANDED,
                    0.7,
                )
            )
            app._panel._on_escape()
            app.update()
            self.assertTrue(
                self.wait_until(
                    app,
                    lambda: not app._panel.wants_open and not app._panel.is_visible,
                    0.7,
                )
            )
            self.assertEqual(app.state(), "normal")
            self.assertFalse(app._minimized_to_tray)

            # 再次打开面板，改用右键菜单/方法最小化，托盘右键“退出” -> 关闭并销毁托盘图标
            app._on_ball_click()
            self.assertTrue(
                self.wait_until(
                    app,
                    lambda: app._panel.wants_open
                    and app._fsm.state == OrbState.EXPANDED,
                    0.7,
                )
            )
            # 再次最小化，托盘右键“退出” -> 关闭并销毁托盘图标
            app.minimize_to_tray()
            app.update()
            self.assertTrue(app._minimized_to_tray)
            tray_obj = created[-1]
            tray_obj.on_quit()
            app._stop_tray_poll()
            app._tray_poll()
            self.assertTrue(app._closed)
            self.assertTrue(tray_obj.destroyed)

            # 托盘创建/注册失败：绝不把球藏掉，并给出提示
            FakeTray.allow_show = False
            app2 = self.make_app()
            self.assertEqual(app2.state(), "normal")
            app2._on_scan(list(FAKE_APPS))
            self.open_panel(app2)
            app2._panel._close_clicked()
            app2.update()
            self.assertEqual(app2.state(), "normal")
            self.assertFalse(app2._minimized_to_tray)
            self.assertTrue(app2._panel.wants_open)
            self.assertIn("托盘不可用", app2._toast._text)


if __name__ == "__main__":
    unittest.main()
