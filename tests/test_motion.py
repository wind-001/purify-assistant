"""purify.motion 单元测试：不依赖 Tk，假 clock + 假 root 驱动调度器。"""

from __future__ import annotations

import ctypes
import math
import os
import unittest
from types import MappingProxyType
from unittest import mock

from purify import motion
from purify.motion import (
    EASINGS,
    EFFECTS,
    SPRINGS,
    TIMING,
    CubicBezier,
    EffectSpec,
    MotionPreferences,
    MotionScheduler,
    SpringSpec,
    SpringValue,
    detect_preferences,
)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeClock:
    """可手动推进的单调时钟（秒）。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeRoot:
    """只实现 Tk 调度相关的两个方法：after / after_cancel。"""

    def __init__(self) -> None:
        self.pending = {}
        self.after_calls = []
        self.cancel_calls = []
        self._next_id = 0
        self.closed = False

    def after(self, ms, callback, *args):
        if self.closed:
            raise RuntimeError("root 已销毁")
        self._next_id += 1
        token = f"after#{self._next_id}"
        self.pending[token] = (ms, callback, args)
        self.after_calls.append((token, ms))
        return token

    def after_cancel(self, token):
        self.cancel_calls.append(token)
        self.pending.pop(token, None)


def run_frame(root: FakeRoot, clock: FakeClock | None = None, dt: float | None = None) -> int:
    """执行一批已挂起的 after 回调（通常只应有一个）。"""
    if clock is not None and dt is not None:
        clock.advance(dt)
    items = list(root.pending.items())
    root.pending.clear()
    for _token, (_ms, callback, args) in items:
        callback(*args)
    return len(items)


def run_until_idle(
    scheduler: MotionScheduler,
    root: FakeRoot,
    clock: FakeClock,
    dt: float,
    max_frames: int = 2000,
) -> int:
    frames = 0
    while scheduler.active_count and frames < max_frames:
        run_frame(root, clock, dt)
        frames += 1
    return frames


def bezier_1d(u: float, p1: float, p2: float) -> float:
    """独立的贝塞尔采样公式（用于校验 CubicBezier）。"""
    inv = 1.0 - u
    return 3.0 * inv * inv * u * p1 + 3.0 * inv * u * u * p2 + u ** 3


def settle_time(spec: SpringSpec, dt: float = 1 / 240, limit: float = 5.0) -> float:
    spring = SpringValue(0.0, spec, target=1.0)
    t = 0.0
    while not spring.settled and t < limit:
        spring.step(dt)
        t += dt
    return t


# ---------------------------------------------------------------------------
# 缓动
# ---------------------------------------------------------------------------


class TestCubicBezier(unittest.TestCase):
    def test_emphasized_matches_spec_curve(self):
        curve = EASINGS["emphasized"]
        self.assertIsInstance(curve, CubicBezier)
        self.assertEqual((curve.x1, curve.y1, curve.x2, curve.y2), (0.2, 0.0, 0.0, 1.0))
        self.assertEqual(curve(0.0), 0.0)
        self.assertEqual(curve(1.0), 1.0)
        self.assertEqual(curve(-2.0), 0.0)
        self.assertEqual(curve(3.0), 1.0)
        # 强调曲线：快速起步，中段已走过大半
        self.assertGreater(curve(0.5), 0.8)
        self.assertLess(curve(0.5), 0.95)

        # 对每个参数 u 求 (x(u), y(u))，再验证曲线在 x 处返回 y
        for i in range(1, 20):
            u = i / 20.0
            x = bezier_1d(u, 0.2, 0.0)
            y = bezier_1d(u, 0.0, 1.0)
            self.assertAlmostEqual(curve(x), y, places=6)

    def test_monotonic_and_bounded(self):
        curve = EASINGS["emphasized"]
        samples = [curve(i / 1000.0) for i in range(1001)]
        self.assertEqual(samples[0], 0.0)
        self.assertEqual(samples[-1], 1.0)
        for a, b in zip(samples, samples[1:]):
            self.assertLessEqual(a, b)
            self.assertGreaterEqual(a, 0.0)
            self.assertLessEqual(b, 1.0)
        self.assertGreater(samples[-1], samples[-2])

    def test_linear_bezier_is_identity(self):
        curve = CubicBezier(0.0, 0.0, 1.0, 1.0)
        for i in range(0, 11):
            t = i / 10.0
            self.assertAlmostEqual(curve(t), t, places=6)

    def test_degenerate_flat_tangents_still_solve(self):
        for bezier in (
            CubicBezier(0.0, 0.0, 0.0, 1.0),
            CubicBezier(1.0, 0.0, 1.0, 1.0),
            CubicBezier(0.0, 1.0, 1.0, 0.0),
        ):
            self.assertEqual(bezier(0.0), 0.0)
            self.assertEqual(bezier(1.0), 1.0)
            for i in range(1, 50):
                out = bezier(i / 50.0)
                self.assertTrue(math.isfinite(out))

    def test_invalid_control_points(self):
        with self.assertRaises(ValueError):
            CubicBezier(1.2, 0.0, 0.0, 1.0)
        with self.assertRaises(ValueError):
            CubicBezier(0.2, 0.0, -0.1, 1.0)
        with self.assertRaises(ValueError):
            CubicBezier(float("nan"), 0.0, 0.0, 1.0)
        with self.assertRaises(ValueError):
            CubicBezier(0.2, float("inf"), 0.0, 1.0)

    def test_non_finite_progress_rejected(self):
        with self.assertRaises(ValueError):
            EASINGS["emphasized"](float("nan"))
        with self.assertRaises(ValueError):
            CubicBezier(0.2, 0.0, 0.0, 1.0)(float("inf"))

    def test_other_easings_are_valid(self):
        for name, curve in EASINGS.items():
            with self.subTest(name=name):
                self.assertTrue(callable(curve))
                self.assertEqual(curve(0.0), 0.0)
                self.assertEqual(curve(1.0), 1.0)
                values = [curve(i / 20.0) for i in range(21)]
                self.assertTrue(all(math.isfinite(v) for v in values))
        self.assertIn("linear", EASINGS)
        self.assertAlmostEqual(EASINGS["linear"](0.37), 0.37)


# ---------------------------------------------------------------------------
# 令牌
# ---------------------------------------------------------------------------


class TestTokens(unittest.TestCase):
    def test_spring_presets(self):
        for name in ("snappy", "standard", "bouncy"):
            with self.subTest(name=name):
                self.assertIn(name, SPRINGS)
                self.assertIsInstance(SPRINGS[name], SpringSpec)
                self.assertGreater(SPRINGS[name].stiffness, 0.0)
        snappy, standard, bouncy = SPRINGS["snappy"], SPRINGS["standard"], SPRINGS["bouncy"]
        # 阻尼比：snappy/standard 临界阻尼，bouncy 欠阻尼
        self.assertAlmostEqual(snappy.damping_ratio, 1.0, delta=0.05)
        self.assertAlmostEqual(standard.damping_ratio, 1.0, delta=0.05)
        self.assertLess(bouncy.damping_ratio, 0.8)
        self.assertGreater(bouncy.damping_ratio, 0.0)
        # snappy 比 standard 更快
        self.assertGreater(snappy.omega, standard.omega)
        self.assertLess(settle_time(snappy), settle_time(standard))

    def test_spring_spec_validation(self):
        spec = SpringSpec("x", stiffness=100.0, damping_ratio=1.0, mass=4.0)
        self.assertAlmostEqual(spec.omega, 5.0)
        self.assertAlmostEqual(spec.damping, 2.0 * 1.0 * math.sqrt(100.0 * 4.0))
        with self.assertRaises(ValueError):
            SpringSpec("x", 0.0, 1.0)
        with self.assertRaises(ValueError):
            SpringSpec("x", 100.0, 0.0)
        with self.assertRaises(ValueError):
            SpringSpec("x", 100.0, 1.0, mass=0.0)
        with self.assertRaises(ValueError):
            SpringSpec("x", float("nan"), 1.0)

    def test_effect_presets(self):
        required = ("micro", "fast", "panel", "snap", "stagger", "tooltip", "toast")
        for name in required:
            with self.subTest(name=name):
                self.assertIn(name, EFFECTS)
                spec = EFFECTS[name]
                self.assertIsInstance(spec, EffectSpec)
                self.assertGreater(spec.duration_ms, 0.0)
                self.assertAlmostEqual(spec.duration, spec.duration_ms / 1000.0)
                self.assertTrue(callable(spec.curve))
                self.assertAlmostEqual(spec.ease(0.0), 0.0)
                self.assertAlmostEqual(spec.ease(1.0), 1.0)
                self.assertAlmostEqual(spec.ease(0.5), float(spec.curve(0.5)))
        # 层级：微交互 < 快速反馈 < 面板过渡；逐项错峰最短
        self.assertLess(EFFECTS["micro"].duration_ms, EFFECTS["fast"].duration_ms)
        self.assertLess(EFFECTS["fast"].duration_ms, EFFECTS["panel"].duration_ms)
        self.assertLess(EFFECTS["stagger"].duration_ms, EFFECTS["micro"].duration_ms)
        # tooltip / toast 的 EFFECTS 时长只是淡入淡出，不包含停留时长
        self.assertLess(EFFECTS["tooltip"].duration_ms, TIMING["tooltip_delay"])
        self.assertLess(EFFECTS["toast"].duration_ms, TIMING["toast_hold"])

    def test_effect_spec_custom_callable_and_validation(self):
        custom = EffectSpec("custom", 125.0, lambda t: t * t)
        self.assertAlmostEqual(custom.duration, 0.125)
        self.assertAlmostEqual(custom.ease(0.5), 0.25)
        self.assertEqual(custom.ease(-1.0), 0.0)
        self.assertEqual(custom.ease(2.0), 1.0)
        with self.assertRaises(ValueError):
            EffectSpec("bad", -1.0)
        with self.assertRaises(ValueError):
            EffectSpec("bad", 100.0, "no-such-easing")
        with self.assertRaises(TypeError):
            EffectSpec("bad", 100.0, 123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            EffectSpec("bad", float("inf"))

    def test_timing_tokens_are_readonly(self):
        self.assertIsInstance(TIMING, MappingProxyType)
        expected = {
            "tooltip_delay": 550,
            "tooltip_hold": 3600,
            "toast_hold": 1800,
            "confirm": 3000,
            "drag_threshold": 6,
            "poll_ms": 120,
            "fullscreen_poll": 1200,
        }
        for name, value in expected.items():
            self.assertIn(name, TIMING)
            self.assertIsInstance(TIMING[name], int)
            self.assertEqual(TIMING[name], value)
        with self.assertRaises(TypeError):
            TIMING["poll_ms"] = 1  # type: ignore[index]
        with self.assertRaises(TypeError):
            del TIMING["poll_ms"]  # type: ignore[attr-defined]
        with self.assertRaises(AttributeError):
            TIMING.pop("poll_ms")  # type: ignore[attr-defined]

    def test_exports(self):
        for name in (
            "SPRINGS", "SpringSpec", "SpringValue",
            "EASINGS", "CubicBezier",
            "EFFECTS", "EffectSpec", "TIMING",
            "MotionScheduler", "MotionHandle",
            "MotionPreferences", "detect_preferences",
        ):
            self.assertIn(name, motion.__all__)
            self.assertTrue(hasattr(motion, name))


# ---------------------------------------------------------------------------
# 弹簧
# ---------------------------------------------------------------------------


class TestSpringValue(unittest.TestCase):
    def test_initial_state(self):
        default = SpringValue()
        self.assertEqual(default.spec, SPRINGS["standard"])
        self.assertEqual(default.value, 0.0)
        self.assertEqual(default.velocity, 0.0)
        self.assertEqual(default.target, 0.0)
        self.assertTrue(default.settled)

        moving = SpringValue(0.0, target=1.0)
        self.assertFalse(moving.settled)
        self.assertEqual(moving.error, 1.0)

        by_name = SpringValue(2.0, "bouncy", velocity=3.0, target=5.0)
        self.assertIs(by_name.spec, SPRINGS["bouncy"])
        self.assertEqual((by_name.value, by_name.velocity, by_name.target), (2.0, 3.0, 5.0))
        with self.assertRaises(KeyError):
            SpringValue(0.0, "no-such-spring")
        with self.assertRaises(TypeError):
            SpringValue(0.0, 12)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            SpringValue(float("nan"))

    def test_critical_damping_closed_form(self):
        spec = SPRINGS["standard"]
        w = math.sqrt(spec.stiffness / spec.mass)
        dt = 0.05
        spring = SpringValue(0.0, spec, target=1.0)
        spring.step(dt)
        # x0=-1, v0=0, b = v0 + w*x0 = -w
        decay = math.exp(-w * dt)
        expected_x = (-1.0 + (-w) * dt) * decay
        expected_v = (w * w * dt) * decay
        self.assertAlmostEqual(spring.value, 1.0 + expected_x, places=12)
        self.assertAlmostEqual(spring.velocity, expected_v, places=9)

    def test_critical_spring_never_overshoots_and_settles(self):
        spring = SpringValue(0.0, SPRINGS["standard"], target=1.0)
        dt = 1 / 240
        peak = 0.0
        for _ in range(int(3.0 / dt)):
            value = spring.step(dt)
            peak = max(peak, value)
            self.assertTrue(math.isfinite(value))
            self.assertLessEqual(value, 1.0 + 1e-9)
        self.assertAlmostEqual(peak, 1.0, places=3)
        self.assertTrue(spring.settled)
        self.assertEqual(spring.value, 1.0)
        self.assertEqual(spring.velocity, 0.0)

    def test_bouncy_spring_overshoots_then_settles(self):
        spec = SPRINGS["bouncy"]
        spring = SpringValue(
            0.0, spec, target=1.0, rest_value=1e-4, rest_velocity=1e-3
        )
        dt = 1 / 240
        peak = 0.0
        for _ in range(int(3.0 / dt)):
            peak = max(peak, spring.step(dt))
        zeta = spec.damping_ratio
        expected_peak = math.exp(-math.pi * zeta / math.sqrt(1.0 - zeta * zeta))
        self.assertGreater(peak, 1.01)
        self.assertAlmostEqual(peak, 1.0 + expected_peak, delta=0.01)
        self.assertTrue(spring.settled)
        self.assertEqual(spring.value, 1.0)
        self.assertEqual(spring.velocity, 0.0)

    def test_overdamped_spring_is_stable(self):
        spec = SpringSpec("over", stiffness=100.0, damping_ratio=2.0)
        spring = SpringValue(0.0, spec, target=2.0)
        dt = 1 / 120
        previous = spring.value
        for _ in range(int(4.0 / dt)):
            value = spring.step(dt)
            self.assertTrue(math.isfinite(value))
            self.assertGreaterEqual(value, previous - 1e-12)
            self.assertLessEqual(value, 2.0 + 1e-9)
            previous = value
        self.assertTrue(spring.settled)
        self.assertEqual(spring.value, 2.0)

    def test_arbitrary_dt_is_numerically_stable(self):
        # 超大 dt 直接收敛，不溢出
        big = SpringValue(0.0, "bouncy", target=1.0)
        value = big.step(1000.0)
        self.assertTrue(math.isfinite(value))
        self.assertTrue(big.settled)
        self.assertEqual(big.value, 1.0)
        self.assertEqual(big.velocity, 0.0)

        # 大量极小子步保持有界并最终收敛
        tiny = SpringValue(0.0, "bouncy", target=1.0)
        for _ in range(3000):
            value = tiny.step(1e-4)
            self.assertTrue(math.isfinite(value))
            self.assertLess(abs(value), 2.0)
        for _ in range(12000):
            tiny.step(1e-4)
        self.assertTrue(tiny.settled)
        self.assertEqual(tiny.value, 1.0)

        # 非正 dt 不改变状态
        still = SpringValue(0.0, target=1.0)
        self.assertEqual(still.step(0.0), 0.0)
        self.assertEqual(still.step(-0.5), 0.0)
        self.assertFalse(still.settled)
        with self.assertRaises(ValueError):
            still.step(float("nan"))
        with self.assertRaises(ValueError):
            still.step(float("inf"))

    def test_set_target_preserves_value_and_velocity(self):
        spring = SpringValue(0.0, SPRINGS["standard"], target=1.0)
        for _ in range(5):
            spring.step(1 / 60)
        value_before = spring.value
        velocity_before = spring.velocity
        self.assertGreater(velocity_before, 0.0)

        spring.set_target(-1.0)
        self.assertEqual(spring.value, value_before)
        self.assertEqual(spring.velocity, velocity_before)
        self.assertEqual(spring.target, -1.0)
        self.assertFalse(spring.settled)

        # 重定向瞬间连续（无位置跳变）
        next_value = spring.step(1e-6)
        self.assertLess(abs(next_value - value_before), 1e-3)

        for _ in range(600):
            spring.step(1 / 120)
        self.assertTrue(spring.settled)
        self.assertEqual(spring.value, -1.0)
        self.assertEqual(spring.velocity, 0.0)

        with self.assertRaises(ValueError):
            spring.set_target(float("nan"))

    def test_rapid_interruption_and_retargeting(self):
        spring = SpringValue(0.0, SPRINGS["bouncy"], target=1.0)
        targets = (1.0, -2.0, 0.5, 3.0, -0.25, 0.0, 2.0)
        dt = 1 / 240
        for i in range(840):
            if i % 20 == 0:
                spring.set_target(targets[(i // 20) % len(targets)])
            value = spring.step(dt)
            self.assertTrue(math.isfinite(value))
            self.assertTrue(math.isfinite(spring.velocity))
            self.assertLess(abs(value), 5.0)
        spring.set_target(0.75)
        for _ in range(1200):
            spring.step(dt)
        self.assertTrue(spring.settled)
        self.assertEqual(spring.value, 0.75)
        self.assertEqual(spring.velocity, 0.0)

    def test_snap(self):
        spring = SpringValue(1.0, target=5.0, velocity=3.0)
        self.assertFalse(spring.settled)
        self.assertEqual(spring.snap(), 5.0)
        self.assertEqual((spring.value, spring.target, spring.velocity), (5.0, 5.0, 0.0))
        self.assertTrue(spring.settled)

        self.assertEqual(spring.snap(2.0), 2.0)
        self.assertEqual((spring.value, spring.target, spring.velocity), (2.0, 2.0, 0.0))
        self.assertTrue(spring.settled)

    def test_settled_tolerances(self):
        loose = SpringValue(0.0, target=0.05, rest_value=0.1, rest_velocity=0.5)
        self.assertTrue(loose.settled)
        # settled 后 step 精确吸附到目标
        self.assertEqual(loose.step(1 / 60), 0.05)
        self.assertEqual(loose.value, 0.05)
        self.assertEqual(loose.velocity, 0.0)

        tight = SpringValue(0.0, target=0.05, rest_value=0.001, rest_velocity=0.01)
        self.assertFalse(tight.settled)
        with self.assertRaises(ValueError):
            SpringValue(0.0, rest_value=-1.0)
        with self.assertRaises(ValueError):
            SpringValue(0.0, rest_velocity=-1.0)


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------


class TestMotionScheduler(unittest.TestCase):
    def test_track_runs_single_ticker_and_stops_when_done(self):
        clock = FakeClock()
        root = FakeRoot()
        scheduler = MotionScheduler(root, fps=60, clock=clock)
        spring = SpringValue(0.0, target=1.0)
        frames = []
        done = []

        handle = scheduler.track(spring, frames.append, lambda: done.append(True))
        self.assertTrue(handle.active)
        self.assertFalse(handle.finished)
        self.assertFalse(handle.cancelled)
        self.assertEqual(scheduler.active_count, 1)
        self.assertTrue(scheduler.ticker_scheduled)
        self.assertEqual(len(root.pending), 1)
        self.assertEqual(len(root.after_calls), 1)
        self.assertEqual(root.after_calls[0][1], scheduler.frame_ms)
        self.assertEqual(scheduler.frame_ms, 17)

        run_frame(root, clock, 1 / 60)
        self.assertEqual(len(frames), 1)
        self.assertGreater(frames[0], 0.0)
        self.assertLess(frames[0], 1.0)
        self.assertEqual(len(root.pending), 1)
        self.assertEqual(len(root.after_calls), 2)

        frames_run = 1
        while handle.active and frames_run < 600:
            run_frame(root, clock, 1 / 60)
            frames_run += 1
            if handle.active:
                self.assertEqual(len(root.pending), 1)
                self.assertEqual(len(root.after_calls), frames_run + 1)
        self.assertFalse(handle.active)
        self.assertTrue(handle.finished)
        self.assertFalse(handle.failed)
        self.assertFalse(handle.cancelled)
        self.assertEqual(done, [True])
        self.assertEqual(frames[-1], 1.0)
        for a, b in zip(frames, frames[1:]):
            self.assertLessEqual(a, b)
        self.assertEqual(spring.value, 1.0)
        self.assertEqual(spring.velocity, 0.0)
        self.assertEqual(scheduler.active_count, 0)
        self.assertFalse(scheduler.ticker_scheduled)
        self.assertEqual(root.pending, {})

        # 完成后不再 after
        calls_after_finish = len(root.after_calls)
        self.assertEqual(run_frame(root, clock, 1 / 60), 0)
        self.assertEqual(len(root.after_calls), calls_after_finish)
        # 已结束的句柄 cancel 无副作用
        handle.cancel()
        self.assertFalse(handle.cancelled)
        self.assertEqual(root.cancel_calls, [])

    def test_already_settled_spring_emits_final_frame_once(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        spring = SpringValue(2.5)
        frames, done = [], []
        handle = scheduler.track(spring, frames.append, lambda: done.append(1))
        self.assertEqual(frames, [])
        self.assertEqual(len(root.pending), 1)
        run_frame(root, clock, 0.01)
        self.assertEqual(frames, [2.5])
        self.assertEqual(done, [1])
        self.assertTrue(handle.finished)
        self.assertEqual(root.pending, {})
        self.assertEqual(len(root.after_calls), 1)

    def test_single_ticker_shared_by_many_jobs(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        springs = [
            SpringValue(0.0, "snappy", target=1.0),
            SpringValue(1.0, "bouncy", target=-1.0),
            SpringValue(0.0, "standard", target=5.0),
        ]
        frame_logs = [[], [], []]
        play_frames, play_done = [], []
        handles = [
            scheduler.track(spring, frame_logs[i].append)
            for i, spring in enumerate(springs)
        ]
        handles.append(scheduler.play("fast", play_frames.append, lambda: play_done.append(1)))
        self.assertEqual(len(root.after_calls), 1)
        self.assertEqual(len(root.pending), 1)
        self.assertEqual(scheduler.active_count, 4)

        frames = 0
        while scheduler.active_count and frames < 400:
            run_frame(root, clock, 0.01)
            frames += 1
            if scheduler.active_count:
                self.assertEqual(len(root.pending), 1)
            else:
                self.assertEqual(root.pending, {})
        self.assertEqual(scheduler.active_count, 0)
        self.assertTrue(all(h.finished for h in handles))
        self.assertEqual([s.value for s in springs], [1.0, -1.0, 5.0])
        self.assertEqual([f[-1] for f in frame_logs], [1.0, -1.0, 5.0])
        self.assertEqual(play_done, [1])
        self.assertEqual(play_frames[-1], 1.0)
        self.assertEqual(root.pending, {})
        # 首帧 1 次 + 之后每个活跃帧 1 次；最后结束帧不再续帧
        self.assertEqual(len(root.after_calls), frames)

    def test_cancel_removes_work_and_stops_ticker_when_idle(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        f1, f2 = [], []
        h1 = scheduler.track(SpringValue(0.0, target=1.0), f1.append)
        h2 = scheduler.track(SpringValue(0.0, target=1.0), f2.append)
        self.assertEqual(len(root.after_calls), 1)

        run_frame(root, clock, 0.01)
        self.assertEqual((len(f1), len(f2)), (1, 1))
        self.assertEqual(len(root.pending), 1)

        h1.cancel()
        h1.cancel()  # 幂等
        self.assertTrue(h1.cancelled)
        self.assertFalse(h1.active)
        self.assertFalse(h1.finished)
        self.assertEqual(scheduler.active_count, 1)
        self.assertEqual(len(root.pending), 1)
        self.assertEqual(root.cancel_calls, [])

        h2.cancel()
        self.assertTrue(h2.cancelled)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(root.pending, {})
        self.assertFalse(scheduler.ticker_scheduled)
        self.assertEqual(len(root.cancel_calls), 1)
        self.assertIsNotNone(root.cancel_calls[0])

        calls_before = len(root.after_calls)
        self.assertEqual(run_frame(root, clock, 0.01), 0)
        self.assertEqual(len(root.after_calls), calls_before)
        self.assertEqual((len(f1), len(f2)), (1, 1))

    def test_self_cancel_during_callback_skips_done_and_continues_others(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        a_frames, a_done, b_frames = [], [], []
        holder = {}

        def on_a(value):
            a_frames.append(value)
            holder["handle"].cancel()

        ha = scheduler.track(SpringValue(0.0, target=1.0), on_a, lambda: a_done.append(1))
        hb = scheduler.track(SpringValue(0.0, target=1.0), b_frames.append)
        holder["handle"] = ha

        run_frame(root, clock, 0.01)
        self.assertEqual(len(a_frames), 1)
        self.assertEqual(a_done, [])
        self.assertTrue(ha.cancelled)
        self.assertFalse(ha.finished)
        self.assertTrue(hb.active)
        self.assertEqual(len(b_frames), 1)
        self.assertEqual(len(root.pending), 1)

        scheduler_guard = 0
        while hb.active and scheduler_guard < 600:
            run_frame(root, clock, 0.01)
            scheduler_guard += 1
        self.assertTrue(hb.finished)
        self.assertEqual(b_frames[-1], 1.0)
        self.assertEqual(len(a_frames), 1)
        self.assertEqual(root.pending, {})

    def test_cancel_other_job_from_callback(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        a_frames, b_frames, b_done = [], [], []
        holder = {}

        def on_a(value):
            a_frames.append(value)
            if len(a_frames) == 1:
                holder["b"].cancel()

        ha = scheduler.track(SpringValue(0.0, target=1.0), on_a)
        hb = scheduler.track(SpringValue(0.0, target=1.0), b_frames.append, lambda: b_done.append(1))
        holder["b"] = hb
        # 让 a 先执行（注册顺序）
        run_frame(root, clock, 0.01)
        self.assertTrue(hb.cancelled)
        self.assertEqual(b_frames, [])
        self.assertEqual(b_done, [])
        self.assertTrue(ha.active)
        self.assertEqual(len(root.pending), 1)
        # 下一帧 b 已被跳过
        run_frame(root, clock, 0.01)
        self.assertEqual(b_frames, [])
        self.assertEqual(len(a_frames), 2)

    def test_job_registered_inside_callback_uses_same_ticker(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        first_frames, second_frames, second_done = [], [], []
        holder = {}

        def on_first(value):
            first_frames.append(value)
            if len(first_frames) == 1:
                holder["second"] = scheduler.track(
                    SpringValue(0.0, "snappy", target=1.0),
                    second_frames.append,
                    lambda: second_done.append(1),
                )

        h1 = scheduler.track(SpringValue(0.0, "standard", target=1.0), on_first)
        self.assertEqual(len(root.after_calls), 1)
        run_frame(root, clock, 0.01)
        self.assertEqual(len(first_frames), 1)
        self.assertEqual(second_frames, [])
        self.assertTrue(holder["second"].active)
        self.assertEqual(len(root.pending), 1)
        self.assertEqual(len(root.after_calls), 2)

        run_frame(root, clock, 0.01)
        self.assertEqual(len(first_frames), 2)
        self.assertEqual(len(second_frames), 1)
        self.assertEqual(len(root.pending), 1)

        guard = 0
        while scheduler.active_count and guard < 600:
            run_frame(root, clock, 0.01)
            guard += 1
        self.assertTrue(h1.finished)
        self.assertTrue(holder["second"].finished)
        self.assertEqual(second_frames[-1], 1.0)
        self.assertEqual(second_done, [1])
        self.assertEqual(root.pending, {})

    def test_exception_in_one_job_does_not_break_others(self):
        clock, root = FakeClock(), FakeRoot()
        errors = []
        scheduler = MotionScheduler(root, fps=100, clock=clock, on_error=errors.append)
        bad_calls, bad_done, good_frames, good_done = [], [], [], []

        def bad_frame(value):
            bad_calls.append(value)
            if len(bad_calls) == 2:
                raise RuntimeError("boom in on_frame")

        h_bad = scheduler.track(
            SpringValue(0.0, "standard", target=1.0), bad_frame, lambda: bad_done.append(1)
        )
        spring_good = SpringValue(0.0, "standard", target=1.0)
        h_good = scheduler.track(spring_good, good_frames.append, lambda: good_done.append(1))

        guard = 0
        while scheduler.active_count and guard < 600:
            run_frame(root, clock, 0.01)
            guard += 1
        self.assertGreater(guard, 2)
        self.assertTrue(h_bad.failed)
        self.assertFalse(h_bad.active)
        self.assertFalse(h_bad.finished)
        self.assertFalse(h_bad.cancelled)
        self.assertEqual(len(bad_calls), 2)
        self.assertEqual(bad_done, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIn("boom in on_frame", str(errors[0]))

        self.assertTrue(h_good.finished)
        self.assertFalse(h_good.failed)
        self.assertEqual(good_done, [1])
        self.assertEqual(good_frames[-1], 1.0)
        self.assertEqual(spring_good.value, 1.0)
        self.assertTrue(spring_good.settled)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(root.pending, {})

    def test_exception_in_play_does_not_break_others(self):
        clock, root = FakeClock(), FakeRoot()
        errors = []
        scheduler = MotionScheduler(root, fps=100, clock=clock, on_error=errors.append)
        bad_values, done_bad, good_values, done_good = [], [], [], []

        def bad_frame(value):
            bad_values.append(value)
            if len(bad_values) == 2:
                raise ValueError("play boom")

        h_bad = scheduler.play("fast", bad_frame, lambda: done_bad.append(1))
        h_good = scheduler.play("fast", good_values.append, lambda: done_good.append(1))
        run_until_idle(scheduler, root, clock, 0.01)
        self.assertTrue(h_bad.failed)
        self.assertFalse(h_bad.finished)
        self.assertEqual(done_bad, [])
        self.assertTrue(h_good.finished)
        self.assertEqual(done_good, [1])
        self.assertEqual(good_values[-1], 1.0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)

    def test_exception_in_on_done_marks_failed_but_others_finish(self):
        clock, root = FakeClock(), FakeRoot()
        errors = []
        scheduler = MotionScheduler(root, fps=100, clock=clock, on_error=errors.append)
        frames, other = [], []

        def bad_done():
            raise ValueError("done boom")

        h1 = scheduler.play("micro", frames.append, bad_done)
        h2 = scheduler.play("fast", other.append)
        run_until_idle(scheduler, root, clock, 0.01)
        self.assertTrue(h1.finished)
        self.assertTrue(h1.failed)
        self.assertFalse(h1.active)
        self.assertTrue(h2.finished)
        self.assertFalse(h2.failed)
        self.assertEqual(other[-1], 1.0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(root.pending, {})

    def test_on_error_callback_itself_raising_is_contained(self):
        clock, root = FakeClock(), FakeRoot()
        seen = []

        def broken_on_error(exc):
            seen.append(exc)
            raise RuntimeError("on_error boom")

        scheduler = MotionScheduler(root, fps=100, clock=clock, on_error=broken_on_error)
        good_frames = []

        def bad(value):
            raise RuntimeError("first boom")

        scheduler.track(SpringValue(0.0, target=1.0), bad)
        h_good = scheduler.track(SpringValue(0.0, target=1.0), good_frames.append)
        with self.assertLogs("purify.motion", level="ERROR"):
            run_until_idle(scheduler, root, clock, 0.01)
        self.assertEqual(len(seen), 1)
        self.assertTrue(h_good.finished)
        self.assertEqual(good_frames[-1], 1.0)
        self.assertEqual(root.pending, {})

    def test_cancel_all(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        handles = [
            scheduler.track(SpringValue(0.0, target=1.0), lambda v: None),
            scheduler.play("panel", lambda v: None),
            scheduler.track(SpringValue(0.0, target=1.0), lambda v: None),
        ]
        self.assertEqual(scheduler.active_count, 3)
        scheduler.cancel_all()
        self.assertEqual(scheduler.active_count, 0)
        self.assertTrue(all(h.cancelled and not h.active for h in handles))
        self.assertEqual(root.pending, {})
        self.assertEqual(len(root.cancel_calls), 1)
        calls = len(root.after_calls)
        self.assertEqual(run_frame(root, clock, 0.01), 0)
        self.assertEqual(len(root.after_calls), calls)

    # -- play -------------------------------------------------------------

    def test_play_progress_easing_and_done(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        effect = EFFECTS["fast"]
        values, done = [], []
        handle = scheduler.play("fast", values.append, lambda: done.append(True))
        self.assertTrue(handle.active)
        self.assertEqual(len(root.after_calls), 1)
        self.assertEqual(root.after_calls[0][1], 10)

        # 160ms / 10ms = 16 帧，末帧精确为 1.0
        expected_frames = 16
        for i in range(expected_frames):
            self.assertTrue(handle.active)
            self.assertEqual(run_frame(root, clock, 0.01), 1)
        self.assertFalse(handle.active)
        self.assertTrue(handle.finished)
        self.assertFalse(handle.failed)
        self.assertEqual(len(values), expected_frames)
        self.assertEqual(done, [True])
        self.assertEqual(values[-1], 1.0)
        for i, value in enumerate(values, start=1):
            expected = 1.0 if i == expected_frames else effect.curve(i * 0.01 / effect.duration)
            self.assertAlmostEqual(value, expected, places=9)
            if i > 1:
                self.assertGreater(value, values[i - 2])
        self.assertGreater(values[0], 0.0)
        # 强调曲线：起步柔和，中段迅速超越线性进度，尾段缓慢收束
        self.assertLess(values[0], 0.01 / effect.duration)
        self.assertGreater(values[8], 8 * 0.01 / effect.duration)
        self.assertEqual(root.pending, {})
        self.assertEqual(len(root.after_calls), expected_frames)
        self.assertFalse(scheduler.ticker_scheduled)

    def test_play_accepts_effect_spec_and_zero_duration(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        values, done = [], []
        spec = EffectSpec("custom-linear", 100.0, "linear")
        handle = scheduler.play(spec, values.append, lambda: done.append(1))
        for _ in range(10):
            run_frame(root, clock, 0.01)
        self.assertFalse(handle.active)
        self.assertEqual(len(values), 10)
        for i, value in enumerate(values, start=1):
            self.assertAlmostEqual(value, i / 10.0, places=9)
        self.assertEqual(done, [1])
        self.assertEqual(root.pending, {})

        instant = EffectSpec("instant", 0.0, "linear")
        values2, done2 = [], []
        h2 = scheduler.play(instant, values2.append, lambda: done2.append(1))
        run_frame(root, clock, 0.01)
        self.assertEqual(values2, [1.0])
        self.assertEqual(done2, [1])
        self.assertTrue(h2.finished)
        self.assertEqual(root.pending, {})

    def test_play_cancel_suppresses_done(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        values, done = [], []
        handle = scheduler.play("panel", values.append, lambda: done.append(1))
        for _ in range(3):
            run_frame(root, clock, 0.01)
        self.assertEqual(len(values), 3)
        handle.cancel()
        self.assertTrue(handle.cancelled)
        self.assertFalse(handle.finished)
        self.assertEqual(done, [])
        self.assertEqual(root.pending, {})
        self.assertFalse(scheduler.ticker_scheduled)
        self.assertEqual(run_frame(root, clock, 0.01), 0)
        self.assertEqual(len(values), 3)

    def test_play_rejects_unknown_effect_and_bad_callbacks(self):
        root, clock = FakeRoot(), FakeClock()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        with self.assertRaises(KeyError):
            scheduler.play("no-such-effect", lambda v: None)
        with self.assertRaises(TypeError):
            scheduler.play(123, lambda v: None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            scheduler.play("fast", None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            scheduler.play("fast", lambda v: None, "not-callable")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            scheduler.track(SpringValue(), None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            scheduler.track("not-a-spring", lambda v: None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            scheduler.track(SpringValue(), lambda v: None, 42)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            MotionScheduler(root, fps=0)
        with self.assertRaises(ValueError):
            MotionScheduler(root, fps=float("nan"))
        with self.assertRaises(ValueError):
            MotionScheduler(root, max_dt=0.0)
        with self.assertRaises(TypeError):
            MotionScheduler(root, on_error="nope")  # type: ignore[arg-type]
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(root.pending, {})

    def test_max_dt_clamps_long_stall(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock, max_dt=0.05)
        values, done = [], []
        handle = scheduler.play(
            EffectSpec("slow", 500.0, "linear"), values.append, lambda: done.append(1)
        )
        # 首帧固定推进一个 interval
        run_frame(root, clock, 0.01)
        self.assertAlmostEqual(values[0], 0.02, places=9)
        # 事件循环卡顿 10 秒：dt 被夹到 max_dt=0.05
        run_frame(root, clock, 10.0)
        self.assertAlmostEqual(values[1], 0.12, places=9)
        self.assertTrue(handle.active)
        self.assertEqual(done, [])

    def test_idle_then_new_job_restarts_cleanly(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock)
        first, second = [], []
        scheduler.play(EffectSpec("first", 100.0, "linear"), first.append)
        run_until_idle(scheduler, root, clock, 0.01)
        self.assertEqual(first[-1], 1.0)
        self.assertEqual(root.pending, {})

        clock.advance(100.0)  # 空闲期间时钟走了很久
        calls = len(root.after_calls)
        scheduler.play(EffectSpec("second", 100.0, "linear"), second.append)
        self.assertEqual(len(root.after_calls), calls + 1)
        run_frame(root, clock, 0.01)  # 首帧不吸收空闲期间的时间
        self.assertEqual(len(second), 1)
        self.assertAlmostEqual(second[0], 0.1, places=9)
        run_until_idle(scheduler, root, clock, 0.01)
        self.assertEqual(second[-1], 1.0)
        self.assertEqual(root.pending, {})

    def test_reduced_motion_finishes_on_next_tick(self):
        clock, root = FakeClock(), FakeRoot()
        scheduler = MotionScheduler(root, fps=100, clock=clock, reduced_motion=True)
        spring = SpringValue(0.0, "bouncy", target=1.0)
        frames, done, play_frames, play_done = [], [], [], []
        h1 = scheduler.track(spring, frames.append, lambda: done.append(True))
        h2 = scheduler.play("panel", play_frames.append, lambda: play_done.append(True))

        # 不在 track()/play() 内同步重入回调
        self.assertEqual(frames, [])
        self.assertEqual(done, [])
        self.assertEqual(play_frames, [])
        self.assertEqual(play_done, [])
        self.assertEqual(len(root.pending), 1)
        self.assertEqual(len(root.after_calls), 1)

        run_frame(root, clock, 0.01)
        self.assertEqual(frames, [1.0])
        self.assertEqual(done, [True])
        self.assertEqual(play_frames, [1.0])
        self.assertEqual(play_done, [True])
        self.assertEqual(spring.value, 1.0)
        self.assertEqual(spring.velocity, 0.0)
        self.assertTrue(spring.settled)
        self.assertTrue(h1.finished)
        self.assertTrue(h2.finished)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(root.pending, {})

    def test_root_failure_is_reported_not_raised(self):
        clock, root = FakeClock(), FakeRoot()
        errors = []
        scheduler = MotionScheduler(root, fps=100, clock=clock, on_error=errors.append)
        root.closed = True
        frames = []
        handle = scheduler.track(SpringValue(0.0, target=1.0), frames.append)
        self.assertTrue(handle.active)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertFalse(scheduler.ticker_scheduled)
        # 仍可正常取消，不会抛异常
        handle.cancel()
        self.assertTrue(handle.cancelled)
        self.assertEqual(scheduler.active_count, 0)
        self.assertEqual(frames, [])


# ---------------------------------------------------------------------------
# 系统偏好
# ---------------------------------------------------------------------------


class TestPreferences(unittest.TestCase):
    def test_preferences_dataclass(self):
        default = MotionPreferences()
        self.assertFalse(default.reduced_motion)
        self.assertFalse(default.high_contrast)
        prefs = MotionPreferences(reduced_motion=True, high_contrast=False)
        self.assertTrue(prefs.reduced_motion)
        self.assertFalse(prefs.high_contrast)
        with self.assertRaises(Exception):
            prefs.reduced_motion = False  # type: ignore[misc]

    def test_non_windows_defaults_without_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(motion.sys, "platform", "linux"):
                with mock.patch.object(motion, "_detect_windows_preferences") as win:
                    prefs = detect_preferences()
                    self.assertEqual(prefs, MotionPreferences(False, False))
                    win.assert_not_called()

    def test_env_truthy_values_force_reduced_motion(self):
        for raw in ("1", "true", "TRUE", "yes", "on", " 1 "):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"PURIFY_REDUCED_MOTION": raw}, clear=True):
                    with mock.patch.object(motion.sys, "platform", "linux"):
                        prefs = detect_preferences()
                        self.assertTrue(prefs.reduced_motion)
                        self.assertFalse(prefs.high_contrast)

    def test_env_falsy_values_override_windows_system_true(self):
        for raw in ("0", "false", "FALSE", "no", "off", " 0 "):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"PURIFY_REDUCED_MOTION": raw}, clear=True):
                    with mock.patch.object(motion.sys, "platform", "win32"):
                        with mock.patch.object(
                            motion, "_detect_windows_preferences", return_value=(True, True)
                        ) as win:
                            prefs = detect_preferences()
                            self.assertFalse(prefs.reduced_motion)
                            self.assertTrue(prefs.high_contrast)
                            win.assert_called_once()

    def test_invalid_or_missing_env_uses_windows_preferences(self):
        for env in ({}, {"PURIFY_REDUCED_MOTION": ""}, {"PURIFY_REDUCED_MOTION": "maybe"}):
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env, clear=True):
                    with mock.patch.object(motion.sys, "platform", "win32"):
                        with mock.patch.object(
                            motion, "_detect_windows_preferences", return_value=(True, True)
                        ) as win:
                            prefs = detect_preferences()
                            self.assertTrue(prefs.reduced_motion)
                            self.assertTrue(prefs.high_contrast)
                            win.assert_called_once()

    def test_windows_detection_failure_is_safe(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(motion.sys, "platform", "win32"):
                with mock.patch.object(
                    motion, "_detect_windows_preferences", side_effect=OSError("registry")
                ):
                    prefs = detect_preferences()
                    self.assertEqual(prefs, MotionPreferences(False, False))

    def test_windows_detection_maps_animation_flag(self):
        with mock.patch.object(motion, "_win_client_area_animation_enabled", return_value=False):
            with mock.patch.object(motion, "_win_high_contrast_enabled", return_value=True):
                self.assertEqual(motion._detect_windows_preferences(), (True, True))
        with mock.patch.object(motion, "_win_client_area_animation_enabled", return_value=True):
            with mock.patch.object(motion, "_win_high_contrast_enabled", return_value=False):
                self.assertEqual(motion._detect_windows_preferences(), (False, False))

    def test_registry_fallback_for_animations(self):
        for raw, expected in (
            ("0", False),
            (0, False),
            ("1", True),
            (1, True),
            (None, True),
            ("garbage", True),
        ):
            with self.subTest(raw=raw):
                with mock.patch.object(
                    ctypes, "WinDLL", side_effect=OSError("no user32"), create=True
                ):
                    with mock.patch.object(
                        motion, "_read_registry_value", return_value=raw
                    ) as reader:
                        self.assertIs(motion._win_client_area_animation_enabled(), expected)
                        reader.assert_called_once_with(
                            r"Control Panel\Desktop\WindowMetrics", "MinAnimate"
                        )

    def test_registry_fallback_for_high_contrast(self):
        for raw, expected in (
            ("127", True),
            (127, True),
            ("126", False),
            (126, False),
            (None, False),
            ("garbage", False),
        ):
            with self.subTest(raw=raw):
                with mock.patch.object(
                    ctypes, "WinDLL", side_effect=OSError("no user32"), create=True
                ):
                    with mock.patch.object(
                        motion, "_read_registry_value", return_value=raw
                    ) as reader:
                        self.assertIs(motion._win_high_contrast_enabled(), expected)
                        reader.assert_called_once_with(
                            r"Control Panel\Accessibility\HighContrast", "Flags"
                        )

    def test_read_registry_value_never_raises(self):
        self.assertIsNone(
            motion._read_registry_value(r"Software\PurifyMotionTest\NoSuchKey", "Nope")
        )

    def test_parse_bool(self):
        for raw in ("1", "true", "Yes", " ON ", "TRUE"):
            self.assertIs(motion._parse_bool(raw), True)
        for raw in ("0", "false", "No", " OFF ", "FALSE"):
            self.assertIs(motion._parse_bool(raw), False)
        for raw in (None, "", "maybe", "2", "enabled=true"):
            self.assertIsNone(motion._parse_bool(raw))


if __name__ == "__main__":
    unittest.main()
