"""purify.geometry / purify.window 的单元测试（纯 unittest，不依赖 Tk）。"""

import ctypes
import math
import os
import types
import unittest
from unittest import mock

from purify import geometry, window
from purify.geometry import (
    Rect,
    SnapResult,
    VelocityTracker,
    drag_position,
    monitors_from_work_areas,
    rubber_band,
    snap_position,
    virtual_desktop_bounds,
)

WORK = Rect(0, 0, 1920, 1040)
BALL = 80
MARGIN = 16
LEFT_X = MARGIN
RIGHT_X = WORK.right - BALL - MARGIN
TOP_Y = MARGIN
BOTTOM_Y = WORK.bottom - BALL - MARGIN


# ---------------------------------------------------------------------------
# Rect
# ---------------------------------------------------------------------------


class RectTests(unittest.TestCase):
    def test_bounds_center_and_area(self):
        rect = Rect(10, 20, 100, 50)
        self.assertEqual(rect.left, 10)
        self.assertEqual(rect.top, 20)
        self.assertEqual(rect.right, 110)
        self.assertEqual(rect.bottom, 70)
        self.assertEqual(rect.center, (60.0, 45.0))
        self.assertEqual(rect.center_x, 60.0)
        self.assertEqual(rect.center_y, 45.0)
        self.assertEqual(rect.area, 5000)
        self.assertEqual(rect.ltrb, (10, 20, 110, 70))
        self.assertEqual(rect.as_tuple(), (10, 20, 100, 50))

    def test_negative_coordinates(self):
        rect = Rect(-1920, -100, 1920, 1080)
        self.assertEqual(rect.left, -1920)
        self.assertEqual(rect.top, -100)
        self.assertEqual(rect.right, 0)
        self.assertEqual(rect.bottom, 980)
        self.assertEqual(rect.center, (-960.0, 440.0))

    def test_contains_point_inclusive(self):
        rect = Rect(0, 0, 100, 50)
        for point in [(0, 0), (50, 25), (100, 50), (100, 0), (0, 50)]:
            self.assertTrue(rect.contains(*point), point)
        self.assertTrue(rect.contains((50, 25)))
        self.assertIn((50, 25), rect)
        for point in [(-1, 0), (0, -1), (101, 0), (0, 51)]:
            self.assertFalse(rect.contains(*point), point)

    def test_contains_rect(self):
        parent = Rect(0, 0, 100, 100)
        self.assertTrue(parent.contains(Rect(10, 10, 50, 50)))
        self.assertTrue(parent.contains(parent))
        self.assertFalse(parent.contains(Rect(50, 50, 100, 100)))
        self.assertFalse(parent.contains(Rect(-1, 0, 10, 10)))

    def test_contains_invalid_argument(self):
        with self.assertRaises(TypeError):
            Rect(0, 0, 10, 10).contains("not-a-point")

    def test_intersects_and_overlap_area(self):
        a = Rect(0, 0, 100, 100)
        b = Rect(50, 50, 100, 100)
        self.assertTrue(a.intersects(b))
        self.assertEqual(a.intersection_area(b), 2500)
        touching = Rect(100, 0, 50, 100)
        self.assertFalse(a.intersects(touching))
        self.assertEqual(a.intersection_area(touching), 0)
        self.assertEqual(a.intersection_area(Rect(500, 500, 1, 1)), 0)

    def test_translated_returns_new_rect(self):
        original = Rect(0, 0, 10, 20)
        moved = original.translated(5, -3)
        self.assertEqual(moved, Rect(5, -3, 10, 20))
        self.assertEqual(original, Rect(0, 0, 10, 20))


# ---------------------------------------------------------------------------
# rubber_band
# ---------------------------------------------------------------------------


class RubberBandTests(unittest.TestCase):
    def test_inside_is_unchanged(self):
        self.assertEqual(rubber_band(50, 0, 100), 50)
        self.assertEqual(rubber_band(0, 0, 100), 0)
        self.assertEqual(rubber_band(100, 0, 100), 100)
        self.assertEqual(rubber_band(-50, -100, 0), -50)

    def test_continuous_at_boundary(self):
        eps = 1e-7
        below = rubber_band(100, 0, 100)
        above = rubber_band(100 + eps, 0, 100)
        self.assertEqual(below, 100)
        self.assertGreater(above, 100)
        self.assertAlmostEqual(above - below, 0.28 * eps, places=10)
        lower_edge = rubber_band(-eps, 0, 100)
        self.assertLess(lower_edge, 0)
        self.assertAlmostEqual(lower_edge, -0.28 * eps, places=10)

    def test_beyond_is_damped_and_capped(self):
        for raw in (110, 150, 200, 500, 1000, 10000, 1e9):
            value = rubber_band(raw, 0, 100, resistance=0.28, max_overshoot=64)
            self.assertGreater(value, 100)
            self.assertLess(value, raw)
            self.assertLessEqual(value - 100, 64)
        # 极大越界量趋近上限，且远未达到上限时保持较小阻尼。
        self.assertAlmostEqual(rubber_band(1e9, 0, 100) - 100, 64, places=6)
        self.assertLess(rubber_band(104, 0, 100) - 100, 64 * 0.28)
        expected = 100 + 64 * math.tanh(0.28 * 200 / 64)
        self.assertAlmostEqual(rubber_band(300, 0, 100), expected)

    def test_monotonic(self):
        previous = -math.inf
        for value in range(-400, 500, 7):
            current = rubber_band(value, 0, 100)
            self.assertGreaterEqual(current, previous)
            if 0 <= value <= 100:
                self.assertEqual(current, value)
            previous = current

    def test_below_lower_is_symmetric(self):
        over = rubber_band(130, 0, 100) - 100
        under = 0 - rubber_band(-30, 0, 100)
        self.assertAlmostEqual(over, under)
        far = rubber_band(-1e9, 0, 100)
        self.assertGreaterEqual(far, -64)
        self.assertAlmostEqual(far, -64, places=6)

    def test_zero_resistance_and_zero_max_overshoot_hard_clamp(self):
        self.assertEqual(rubber_band(500, 0, 100, resistance=0.0), 100)
        self.assertEqual(rubber_band(-500, 0, 100, resistance=0.0), 0)
        self.assertEqual(rubber_band(500, 0, 100, max_overshoot=0), 100)
        self.assertEqual(rubber_band(-500, 0, 100, max_overshoot=0), 0)

    def test_swapped_bounds(self):
        self.assertEqual(rubber_band(50, 100, 0), 50)
        self.assertGreater(rubber_band(150, 100, 0), 100)

    def test_non_finite_values_are_safe(self):
        self.assertEqual(rubber_band(float("nan"), 0, 100), 0)
        self.assertLessEqual(rubber_band(float("inf"), 0, 100), 164)
        self.assertGreaterEqual(rubber_band(float("-inf"), 0, 100), -64)


# ---------------------------------------------------------------------------
# monitors_from_work_areas / virtual_desktop_bounds
# ---------------------------------------------------------------------------


class MonitorHelperTests(unittest.TestCase):
    def test_ltrb_tuples_to_rects(self):
        rects = monitors_from_work_areas(
            [(0, 0, 1920, 1040), (-1920, 0, 0, 1040), (1920, -200, 4480, 880)]
        )
        self.assertEqual(
            rects,
            [
                Rect(0, 0, 1920, 1040),
                Rect(-1920, 0, 1920, 1040),
                Rect(1920, -200, 2560, 1080),
            ],
        )

    def test_mixed_forms_and_invalid_entries(self):
        rects = monitors_from_work_areas(
            [
                Rect(0, 0, 100, 100),
                (100, 0, 300, 200),
                {"left": -50, "top": 0, "right": 0, "bottom": 100},
                {"x": 5, "y": 6, "width": 7, "height": 8},
                (0, 0, 0, 100),          # 零宽
                (100, 100, 50, 50),      # 反向
                None,
                "bad",
                (1, 2, 3),               # 长度不对
            ]
        )
        self.assertEqual(
            rects,
            [
                Rect(0, 0, 100, 100),
                Rect(100, 0, 200, 200),
                Rect(-50, 0, 50, 100),
                Rect(5, 6, 7, 8),
            ],
        )

    def test_empty_and_none(self):
        self.assertEqual(monitors_from_work_areas([]), [])
        self.assertEqual(monitors_from_work_areas(()), [])
        self.assertEqual(monitors_from_work_areas(None), [])

    def test_single_rect_or_tuple(self):
        self.assertEqual(
            monitors_from_work_areas(Rect(0, 0, 10, 20)), [Rect(0, 0, 10, 20)]
        )
        self.assertEqual(
            monitors_from_work_areas((0, 0, 10, 20)), [Rect(0, 0, 10, 20)]
        )
        self.assertEqual(
            monitors_from_work_areas({"left": 0, "top": 0, "right": 10, "bottom": 20}),
            [Rect(0, 0, 10, 20)],
        )

    def test_virtual_desktop_bounds(self):
        bounds = virtual_desktop_bounds(
            [(-1920, 0, 0, 1040), (0, 0, 2560, 1400), (-1920, 900, -100, 1300)]
        )
        self.assertEqual(bounds, Rect(-1920, 0, 4480, 1400))
        self.assertIsNone(virtual_desktop_bounds([]))


# ---------------------------------------------------------------------------
# drag_position
# ---------------------------------------------------------------------------


class DragPositionTests(unittest.TestCase):
    def test_inside_union_follows_target_as_int(self):
        x, y = drag_position(100, 200, BALL, BALL, [WORK])
        self.assertEqual((x, y), (100, 200))
        self.assertIsInstance(x, int)
        self.assertIsInstance(y, int)
        x, y = drag_position(100.4, 200.6, BALL, BALL, [WORK])
        self.assertEqual((x, y), (100, 201))

    def test_right_overflow_is_damped_and_capped(self):
        hi = WORK.right - BALL
        target = hi + 200
        x, y = drag_position(target, 400, BALL, BALL, [WORK])
        expected_x = hi + 64 * math.tanh(0.28 * 200 / 64)
        self.assertEqual(x, round(expected_x))
        self.assertGreater(x, hi)
        self.assertLess(x, target)
        self.assertLessEqual(x - hi, 64)
        self.assertEqual(y, 400)
        # 拖得再远，越界也不超过 max_overshoot。
        far_x, _ = drag_position(1_000_000, 400, BALL, BALL, [WORK])
        self.assertLessEqual(far_x - hi, 64)
        self.assertGreaterEqual(far_x, hi)

    def test_left_overflow_supports_negative_monitor(self):
        monitors = [(-1920, 0, 0, 1040), (0, 0, 1920, 1040)]
        lo = -1920
        x, y = drag_position(lo - 200, 400, BALL, BALL, monitors)
        expected = lo - 64 * math.tanh(0.28 * 200 / 64)
        self.assertEqual(x, round(expected))
        self.assertLess(x, lo)
        self.assertGreaterEqual(x, lo - 64)
        self.assertEqual(y, 400)
        # 负坐标显示器内部完全自由，不受 0 边界影响。
        self.assertEqual(drag_position(-1200, 300, BALL, BALL, monitors), (-1200, 300))

    def test_top_bottom_damping(self):
        hi_y = WORK.bottom - BALL
        _, y1 = drag_position(100, -500, BALL, BALL, [WORK])
        _, y_bottom = drag_position(100, hi_y + 2000, BALL, BALL, [WORK])
        self.assertLess(y1, 0)
        self.assertGreaterEqual(y1, -64)
        self.assertGreater(y_bottom, hi_y)
        self.assertLessEqual(y_bottom - hi_y, 64)

    def test_empty_monitors_passthrough(self):
        self.assertEqual(drag_position(12.6, -5.2, BALL, BALL, []), (13, -5))
        self.assertEqual(drag_position(12, 34, BALL, BALL, None), (12, 34))

    def test_accepts_raw_ltrb_tuples_and_rect(self):
        monitors_tuple = [(-1920, 0, 0, 1040), (0, 0, 1920, 1040)]
        monitors_rect = [Rect(-1920, 0, 1920, 1040), Rect(0, 0, 1920, 1040)]
        for target in [(-1200, 300), (500, 400), (-2500, 200), (2500, 1200)]:
            self.assertEqual(
                drag_position(*target, BALL, BALL, monitors_tuple),
                drag_position(*target, BALL, BALL, monitors_rect),
            )
        self.assertEqual(
            drag_position(100, 200, BALL, BALL, Rect(0, 0, 1920, 1040)),
            (100, 200),
        )

    def test_non_rectangular_layout_uses_union_bounds(self):
        # L 形布局：右侧显示器更靠上、更宽，并集为 (-? 0, -200) 到 (3200, 1080)。
        monitors = [Rect(0, 0, 1280, 1024), Rect(1280, -200, 1920, 1080)]
        self.assertEqual(
            drag_position(1500, -100, BALL, BALL, monitors), (1500, -100)
        )
        hi_x = 3200 - BALL
        x, _ = drag_position(5000, 500, BALL, BALL, monitors)
        self.assertGreater(x, hi_x)
        self.assertLessEqual(x - hi_x, 64)


# ---------------------------------------------------------------------------
# VelocityTracker
# ---------------------------------------------------------------------------


class VelocityTrackerTests(unittest.TestCase):
    def test_needs_at_least_two_samples(self):
        tracker = VelocityTracker()
        self.assertEqual(tracker.velocity(), (0.0, 0.0))
        tracker.add(10, 10, t=1.0)
        self.assertEqual(tracker.velocity(), (0.0, 0.0))
        tracker.add(10, 10, t=1.05)
        self.assertEqual(tracker.velocity(now=1.05), (0.0, 0.0))

    def test_basic_velocity_px_per_second(self):
        tracker = VelocityTracker()
        tracker.add(0, 0, t=0.0)
        tracker.add(10, 5, t=0.05)
        tracker.add(30, 15, t=0.1)
        vx, vy = tracker.velocity()
        self.assertAlmostEqual(vx, 300.0, places=6)
        self.assertAlmostEqual(vy, 150.0, places=6)

    def test_only_recent_window_is_used(self):
        tracker = VelocityTracker()
        tracker.add(0, 0, t=0.0)
        tracker.add(100, 0, t=0.05)   # 早期快速移动，应被窗口排除
        tracker.add(100, 0, t=0.15)
        tracker.add(105, 0, t=0.18)
        vx, vy = tracker.velocity(now=0.18)
        self.assertAlmostEqual(vx, 5 / 0.03, places=6)
        self.assertAlmostEqual(vy, 0.0, places=6)

    def test_velocity_drops_to_zero_after_pause(self):
        tracker = VelocityTracker()
        tracker.add(0, 0, t=0.0)
        tracker.add(50, 0, t=0.05)
        self.assertEqual(tracker.velocity(now=0.3), (0.0, 0.0))

    def test_out_of_order_samples_ignored(self):
        tracker = VelocityTracker()
        tracker.add(0, 0, t=1.0)
        tracker.add(100, 0, t=0.9)  # 乱序，丢弃
        tracker.add(20, 0, t=1.05)
        self.assertEqual(len(tracker), 2)
        vx, vy = tracker.velocity()
        self.assertAlmostEqual(vx, 400.0, places=6)
        self.assertEqual(vy, 0.0)

    def test_same_timestamp_replaces_latest(self):
        tracker = VelocityTracker()
        tracker.add(0, 0, t=1.0)
        tracker.add(10, 0, t=1.0)
        self.assertEqual(len(tracker), 1)
        self.assertEqual(tracker.velocity(now=1.0), (0.0, 0.0))
        tracker.add(20, 0, t=1.1)
        vx, _ = tracker.velocity()
        self.assertAlmostEqual(vx, 100.0, places=6)

    def test_reset(self):
        tracker = VelocityTracker()
        tracker.add(0, 0, t=0.0)
        tracker.add(30, 0, t=0.1)
        self.assertGreater(tracker.velocity()[0], 0)
        tracker.reset()
        self.assertEqual(len(tracker), 0)
        self.assertEqual(tracker.velocity(), (0.0, 0.0))
        tracker.add(0, 0, t=2.0)
        tracker.add(30, 0, t=2.1)
        self.assertAlmostEqual(tracker.velocity()[0], 300.0, places=6)

    def test_reverse_motion_uses_net_displacement(self):
        tracker = VelocityTracker()
        tracker.add(0, 0, t=0.0)
        tracker.add(10, 0, t=0.05)
        tracker.add(5, 0, t=0.1)
        vx, _ = tracker.velocity(now=0.1)
        self.assertAlmostEqual(vx, 50.0, places=6)

    def test_non_finite_samples_ignored(self):
        tracker = VelocityTracker()
        tracker.add(float("nan"), 0, t=0.0)
        self.assertEqual(len(tracker), 0)
        tracker.add(0, 0, t=0.01)
        tracker.add(10, 0, t=0.11)
        vx, _ = tracker.velocity(now=0.11)
        self.assertAlmostEqual(vx, 100.0, places=6)

    def test_auto_clock_uses_monotonic_now(self):
        with mock.patch.object(
            geometry, "_monotonic", side_effect=[10.0, 10.05, 10.05]
        ):
            tracker = VelocityTracker()
            tracker.add(0, 0)
            tracker.add(20, 0)
            vx, vy = tracker.velocity()
        self.assertAlmostEqual(vx, 400.0, places=6)
        self.assertAlmostEqual(vy, 0.0, places=6)

    def test_auto_clock_goes_stale(self):
        with mock.patch.object(
            geometry, "_monotonic", side_effect=[10.0, 10.05, 10.25]
        ):
            tracker = VelocityTracker()
            tracker.add(0, 0)
            tracker.add(20, 0)
            self.assertEqual(tracker.velocity(), (0.0, 0.0))


# ---------------------------------------------------------------------------
# snap_position
# ---------------------------------------------------------------------------


class SnapPositionTests(unittest.TestCase):
    def assertInside(self, result, monitor, width=BALL, height=BALL):
        self.assertIsInstance(result.x, int)
        self.assertIsInstance(result.y, int)
        self.assertGreaterEqual(result.x, math.ceil(monitor.left))
        self.assertLessEqual(result.x + width, monitor.right)
        self.assertGreaterEqual(result.y, math.ceil(monitor.top))
        self.assertLessEqual(result.y + height, monitor.bottom)

    def test_nearest_edge_left_and_right(self):
        left = snap_position(100, 400, BALL, BALL, [WORK])
        self.assertIsInstance(left, SnapResult)
        self.assertEqual(left.edge, "left")
        self.assertIsNone(left.corner)
        self.assertEqual((left.x, left.y), (LEFT_X, 400))
        self.assertEqual(left.monitor, WORK)
        self.assertEqual(left.monitor_index, 0)
        self.assertInside(left, WORK)

        right = snap_position(1500, 400, BALL, BALL, [WORK])
        self.assertEqual(right.edge, "right")
        self.assertIsNone(right.corner)
        self.assertEqual((right.x, right.y), (RIGHT_X, 400))
        self.assertInside(right, WORK)

    def test_center_tie_prefers_left(self):
        # 窗口中心正好在工作区水平中心（960）。
        result = snap_position(920, 400, BALL, BALL, [WORK])
        self.assertEqual(result.edge, "left")
        self.assertEqual(result.x, LEFT_X)

    def test_velocity_flings_to_edge(self):
        right = snap_position(100, 400, BALL, BALL, [WORK], velocity=(900, 0))
        self.assertEqual((right.edge, right.x, right.y), ("right", RIGHT_X, 400))
        self.assertIsNone(right.corner)

        left = snap_position(1700, 400, BALL, BALL, [WORK], velocity=(-900, 0))
        self.assertEqual((left.edge, left.x, left.y), ("left", LEFT_X, 400))
        self.assertIsNone(left.corner)

    def test_fling_threshold_is_inclusive_and_needs_sign(self):
        at_threshold = snap_position(
            100, 400, BALL, BALL, [WORK], velocity=(650, 0)
        )
        self.assertEqual(at_threshold.edge, "right")
        negative = snap_position(
            1700, 400, BALL, BALL, [WORK], velocity=(-650, 0)
        )
        self.assertEqual(negative.edge, "left")
        below = snap_position(100, 400, BALL, BALL, [WORK], velocity=(649, 0))
        self.assertEqual(below.edge, "left")
        # 反向速度不会把左侧窗口甩到相反方向。
        opposite = snap_position(100, 400, BALL, BALL, [WORK], velocity=(-900, 0))
        self.assertEqual(opposite.edge, "left")

    def test_near_corner_zone_snaps_to_corner(self):
        top_left = snap_position(30, 20, BALL, BALL, [WORK])
        self.assertEqual(top_left.edge, "left")
        self.assertEqual(top_left.corner, "top-left")
        self.assertEqual((top_left.x, top_left.y), (LEFT_X, TOP_Y))
        self.assertInside(top_left, WORK)

        top_right = snap_position(1880, 10, BALL, BALL, [WORK])
        self.assertEqual((top_right.edge, top_right.corner), ("right", "top-right"))
        self.assertEqual((top_right.x, top_right.y), (RIGHT_X, TOP_Y))

        bottom_right = snap_position(1800, 930, BALL, BALL, [WORK])
        self.assertEqual(
            (bottom_right.edge, bottom_right.corner), ("right", "bottom-right")
        )
        self.assertEqual((bottom_right.x, bottom_right.y), (RIGHT_X, BOTTOM_Y))

        bottom_left = snap_position(50, 1000, BALL, BALL, [WORK])
        self.assertEqual(
            (bottom_left.edge, bottom_left.corner), ("left", "bottom-left")
        )
        self.assertEqual((bottom_left.x, bottom_left.y), (LEFT_X, BOTTOM_Y))

    def test_corner_zone_boundary(self):
        # 顶边距离正好等于 corner_zone → 角落；超出 1px → 普通边停靠。
        at_zone = snap_position(30, 96, BALL, BALL, [WORK])
        self.assertEqual(at_zone.corner, "top-left")
        self.assertEqual(at_zone.y, TOP_Y)
        outside = snap_position(30, 97, BALL, BALL, [WORK])
        self.assertIsNone(outside.corner)
        self.assertEqual(outside.y, 97)

        # 底边距离：bottom - (y + h) <= 96
        y_bottom_zone = WORK.bottom - BALL - 96
        at_bottom = snap_position(30, y_bottom_zone, BALL, BALL, [WORK])
        self.assertEqual(at_bottom.corner, "bottom-left")
        self.assertEqual(at_bottom.y, BOTTOM_Y)
        below_zone = snap_position(30, y_bottom_zone - 1, BALL, BALL, [WORK])
        self.assertIsNone(below_zone.corner)
        self.assertEqual(below_zone.y, y_bottom_zone - 1)

    def test_vertical_fling_snaps_to_corner(self):
        down = snap_position(100, 500, BALL, BALL, [WORK], velocity=(0, 900))
        self.assertEqual((down.edge, down.corner), ("left", "bottom-left"))
        self.assertEqual((down.x, down.y), (LEFT_X, BOTTOM_Y))

        up = snap_position(1700, 500, BALL, BALL, [WORK], velocity=(0, -900))
        self.assertEqual((up.edge, up.corner), ("right", "top-right"))
        self.assertEqual((up.x, up.y), (RIGHT_X, TOP_Y))

        diagonal = snap_position(
            100, 500, BALL, BALL, [WORK], velocity=(900, -900)
        )
        self.assertEqual((diagonal.edge, diagonal.corner), ("right", "top-right"))
        self.assertEqual((diagonal.x, diagonal.y), (RIGHT_X, TOP_Y))

        # 垂直速度未达阈值时，屏幕中部仍保持普通左右停靠。
        slow = snap_position(100, 500, BALL, BALL, [WORK], velocity=(0, 649))
        self.assertIsNone(slow.corner)
        self.assertEqual((slow.edge, slow.y), ("left", 500))

    def test_corner_zone_zero_only_disables_near_corner(self):
        near = snap_position(30, 20, BALL, BALL, [WORK], corner_zone=0)
        self.assertIsNone(near.corner)
        self.assertEqual((near.edge, near.x, near.y), ("left", LEFT_X, 20))
        edge = snap_position(30, 0, BALL, BALL, [WORK], corner_zone=0)
        self.assertEqual(edge.corner, "top-left")
        self.assertEqual(edge.y, TOP_Y)
        flung = snap_position(
            100, 500, BALL, BALL, [WORK], velocity=(0, 900), corner_zone=0
        )
        self.assertEqual(flung.corner, "bottom-left")

    def test_margin_clipped_to_half_free_space(self):
        wide = 1900  # 剩余 20px，margin 16 装不下两侧，折半为 10。
        left = snap_position(10, 500, wide, BALL, [WORK])
        right = snap_position(1900, 500, wide, BALL, [WORK])
        self.assertEqual(left.x, 10)
        self.assertEqual(right.x, 10)
        self.assertInside(left, WORK, width=wide)
        self.assertInside(right, WORK, width=wide)

        zero_margin = snap_position(100, 500, BALL, BALL, [WORK], margin=0)
        self.assertEqual(zero_margin.x, 0)
        corner = snap_position(10, 10, BALL, BALL, [WORK], margin=0)
        self.assertEqual((corner.x, corner.y), (0, 0))

    def test_window_larger_than_work_area_pins_to_top_left(self):
        result = snap_position(500, 500, 2500, 1200, [WORK], velocity=(900, 900))
        self.assertEqual((result.x, result.y), (0, 0))
        self.assertEqual(result.edge, "right")
        self.assertEqual(result.corner, "bottom-right")
        self.assertIsInstance(result.x, int)
        self.assertIsInstance(result.y, int)

    def test_work_area_not_starting_at_origin(self):
        work = Rect(0, 40, 1920, 1000)  # 顶部有 40px 面板/任务栏
        result = snap_position(100, 900, BALL, BALL, [work])
        self.assertEqual(result.corner, "bottom-left")
        self.assertEqual((result.x, result.y), (16, work.bottom - BALL - 16))
        self.assertInside(result, work)

    def test_negative_coordinate_multi_monitor(self):
        left_mon = Rect(-1920, 0, 1920, 1040)
        right_mon = Rect(0, 0, 2560, 1400)
        monitors = [left_mon, right_mon]

        far_left = snap_position(-1500, 300, BALL, BALL, monitors)
        self.assertEqual((far_left.edge, far_left.corner), ("left", None))
        self.assertEqual((far_left.x, far_left.y), (-1920 + 16, 300))
        self.assertEqual(far_left.monitor, left_mon)
        self.assertEqual(far_left.monitor_index, 0)
        self.assertLess(far_left.x, 0)
        self.assertInside(far_left, left_mon)

        inner_right = snap_position(-300, 300, BALL, BALL, monitors)
        self.assertEqual((inner_right.edge, inner_right.corner), ("right", None))
        self.assertEqual((inner_right.x, inner_right.y), (0 - 16 - BALL, 300))
        self.assertEqual(inner_right.monitor, left_mon)
        self.assertInside(inner_right, left_mon)

        flung_left = snap_position(
            -300, 300, BALL, BALL, monitors, velocity=(-900, 0)
        )
        self.assertEqual(flung_left.edge, "left")
        self.assertEqual(flung_left.x, -1920 + 16)

        flung_right = snap_position(
            -300, 300, BALL, BALL, monitors, velocity=(900, 0)
        )
        self.assertEqual(flung_right.edge, "right")
        self.assertEqual(flung_right.x, -16 - BALL)

        corner = snap_position(-120, 10, BALL, BALL, monitors)
        self.assertEqual((corner.edge, corner.corner), ("right", "top-right"))
        self.assertEqual((corner.x, corner.y), (-16 - BALL, 16))

        on_right = snap_position(2500, 500, BALL, BALL, monitors)
        self.assertEqual(on_right.monitor, right_mon)
        self.assertEqual(on_right.monitor_index, 1)
        self.assertEqual(on_right.edge, "right")
        self.assertEqual(on_right.x, 2560 - BALL - 16)
        self.assertInside(on_right, right_mon)

    def test_window_spanning_monitors_picks_majority_overlap(self):
        left_mon = Rect(-1920, 0, 1920, 1040)
        right_mon = Rect(0, 0, 2560, 1400)
        monitors = [left_mon, right_mon]

        # 各占一半：中心 (0, 300) 落在右屏（半开区间），选右屏左缘。
        tied = snap_position(-40, 300, BALL, BALL, monitors)
        self.assertEqual(tied.monitor, right_mon)
        self.assertEqual(tied.monitor_index, 1)
        self.assertEqual(tied.edge, "left")
        self.assertEqual((tied.x, tied.y), (16, 300))

        # 大部分在左屏：选左屏。
        mostly_left = snap_position(-70, 300, BALL, BALL, monitors)
        self.assertEqual(mostly_left.monitor, left_mon)
        self.assertEqual(mostly_left.edge, "right")
        self.assertEqual(mostly_left.x, -16 - BALL)

    def test_off_screen_window_picks_nearest_monitor(self):
        left_mon = Rect(-1920, 0, 1920, 1040)
        right_mon = Rect(0, 0, 2560, 1400)
        result = snap_position(-5000, 300, BALL, BALL, [left_mon, right_mon])
        self.assertEqual(result.monitor, left_mon)
        self.assertEqual(result.edge, "left")
        self.assertEqual(result.x, -1920 + 16)
        self.assertInside(result, left_mon)

    def test_accepts_raw_work_area_tuples(self):
        from_tuple = snap_position(100, 400, BALL, BALL, [(0, 0, 1920, 1040)])
        from_rect = snap_position(100, 400, BALL, BALL, [WORK])
        self.assertEqual(from_tuple.x, from_rect.x)
        self.assertEqual(from_tuple.y, from_rect.y)
        self.assertEqual(from_tuple.edge, "left")
        self.assertEqual(from_tuple.monitor, WORK)

    def test_no_monitors_is_safe(self):
        result = snap_position(12.6, -5.4, BALL, BALL, [])
        self.assertEqual((result.x, result.y), (13, -5))
        self.assertIsNone(result.edge)
        self.assertIsNone(result.corner)
        self.assertIsNone(result.monitor)
        self.assertEqual(result.monitor_index, -1)

    def test_custom_margin_and_fling_speed(self):
        result = snap_position(100, 400, BALL, BALL, [WORK], margin=32)
        self.assertEqual(result.x, 32)
        flung = snap_position(
            100, 400, BALL, BALL, [WORK], velocity=(150, 0), fling_speed=100
        )
        self.assertEqual(flung.edge, "right")

    def test_malformed_velocity_is_treated_as_zero(self):
        result = snap_position(
            100, 400, BALL, BALL, [WORK], velocity=(float("nan"), float("inf"))
        )
        self.assertEqual((result.edge, result.x, result.y), ("left", LEFT_X, 400))
        fallback = snap_position(100, 400, BALL, BALL, [WORK], velocity=None)
        self.assertEqual(fallback.edge, "left")

    def test_result_always_inside_selected_monitor(self):
        left_mon = Rect(-1920, 0, 1920, 1040)
        right_mon = Rect(0, 0, 2560, 1400)
        monitors = [left_mon, right_mon]
        velocities = [
            (0, 0),
            (900, 0),
            (-900, 0),
            (0, 900),
            (0, -900),
            (800, 800),
            (-800, -800),
            (300, -200),
        ]
        positions = [
            (-2000, -100),
            (-1800, 20),
            (-1000, 500),
            (-100, 1000),
            (0, 500),
            (1279, 600),
            (1300, 1300),
            (2500, 700),
            (4000, 5000),
        ]
        for x, y in positions:
            for velocity in velocities:
                with self.subTest(x=x, y=y, velocity=velocity):
                    result = snap_position(
                        x, y, BALL, BALL, monitors, velocity=velocity
                    )
                    self.assertIn(result.edge, ("left", "right"))
                    self.assertIsNotNone(result.monitor)
                    if result.corner is not None:
                        self.assertIn(
                            result.corner,
                            ("top-left", "top-right", "bottom-left", "bottom-right"),
                        )
                        self.assertTrue(result.corner.endswith(result.edge))
                    self.assertInside(result, result.monitor)


# ---------------------------------------------------------------------------
# window
# ---------------------------------------------------------------------------


class WindowModuleTests(unittest.TestCase):
    MONITORS = [
        ((0, 0, 1920, 1040), (0, 0, 1920, 1080)),
        ((-1920, 0, 0, 1040), (-1920, 0, 0, 1080)),
    ]

    # ---- 非 Windows 降级 --------------------------------------------------

    def test_non_windows_safe_defaults(self):
        with mock.patch.object(window, "_IS_WINDOWS", False):
            self.assertFalse(window.enable_dpi_awareness())
            self.assertEqual(window.list_work_areas(), [])
            self.assertEqual(window.list_monitor_bounds(), [])
            self.assertFalse(window.foreground_covers_monitor())
            self.assertEqual(window.dpi_for_window(123), 96)
            self.assertEqual(window.system_dpi(), 96)

    # ---- _rect_covers ------------------------------------------------------

    def test_rect_covers(self):
        covers = window._rect_covers
        self.assertTrue(covers((0, 0, 1920, 1080), (0, 0, 1920, 1080)))
        self.assertTrue(covers((-10, -10, 1930, 1090), (0, 0, 1920, 1080)))
        self.assertTrue(covers((-1920, 0, 0, 1080), (-1920, 0, 0, 1080)))
        self.assertFalse(covers((0, 0, 1919, 1080), (0, 0, 1920, 1080)))
        self.assertFalse(covers((0, 0, 1920, 1079), (0, 0, 1920, 1080)))
        self.assertFalse(covers((1, 0, 1920, 1080), (0, 0, 1920, 1080)))
        self.assertFalse(covers((0, 1, 1920, 1080), (0, 0, 1920, 1080)))
        self.assertFalse(covers((0, 0, 1920, 1040), (0, 0, 1920, 1080)))
        self.assertFalse(covers(None, (0, 0, 10, 10)))
        self.assertFalse(covers((0, 0, 1), (0, 0, 10, 10)))

    # ---- foreground_covers_monitor ----------------------------------------

    def _call_fg(
        self,
        *,
        hwnd=111,
        rect=(0, 0, 1920, 1080),
        pid=None,
        cls="Chrome_WidgetWin_1",
        monitors=None,
        ignore=None,
        fg_error=None,
        enum_error=None,
        rect_none=False,
    ):
        if pid is None:
            pid = os.getpid() + 1
        enum_kwargs = (
            {"side_effect": enum_error}
            if enum_error is not None
            else {
                "return_value": self.MONITORS if monitors is None else monitors
            }
        )
        fg_kwargs = (
            {"side_effect": fg_error}
            if fg_error is not None
            else {"return_value": hwnd}
        )
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(window, "_enumerate_monitors", **enum_kwargs), \
             mock.patch.object(window, "_get_foreground_window", **fg_kwargs), \
             mock.patch.object(
                 window, "_get_window_rect", return_value=None if rect_none else rect
             ), \
             mock.patch.object(window, "_window_process_id", return_value=pid), \
             mock.patch.object(window, "_get_window_class", return_value=cls):
            if ignore is None:
                return window.foreground_covers_monitor()
            return window.foreground_covers_monitor(ignore)

    def test_foreground_fullscreen_primary_is_true(self):
        self.assertTrue(self._call_fg(rect=(0, 0, 1920, 1080)))
        self.assertTrue(self._call_fg(rect=(-10, -10, 1930, 1090)))

    def test_foreground_fullscreen_negative_monitor_is_true(self):
        self.assertTrue(self._call_fg(rect=(-1920, 0, 0, 1080)))
        self.assertTrue(self._call_fg(rect=(-2000, -50, 100, 1200)))

    def test_foreground_partial_does_not_cover(self):
        self.assertFalse(self._call_fg(rect=(0, 0, 1919, 1080)))
        self.assertFalse(self._call_fg(rect=(0, 0, 1920, 1079)))
        self.assertFalse(self._call_fg(rect=(1, 0, 1920, 1080)))
        self.assertFalse(self._call_fg(rect=(100, 100, 1800, 1000)))

    def test_foreground_covering_only_work_area_is_false(self):
        # 被任务栏截掉一截的最大化窗口不算完整覆盖显示器。
        self.assertFalse(self._call_fg(rect=(0, 0, 1920, 1040)))

    def test_foreground_without_monitors_is_false(self):
        self.assertFalse(self._call_fg(monitors=[]))

    def test_ignore_hwnds_by_int_and_handle(self):
        self.assertFalse(self._call_fg(ignore=[111]))
        self.assertFalse(self._call_fg(ignore=[999, 111]))
        self.assertFalse(self._call_fg(ignore=[ctypes.c_void_p(111)]))
        self.assertTrue(self._call_fg(ignore=[222]))
        self.assertTrue(self._call_fg(ignore=[]))

    def test_own_process_is_ignored(self):
        self.assertFalse(self._call_fg(pid=os.getpid()))

    def test_shell_windows_are_ignored(self):
        for cls in (
            "Progman",
            "WorkerW",
            "Shell_TrayWnd",
            "Shell_SecondaryTrayWnd",
            "MultitaskingViewFrame",
        ):
            with self.subTest(cls=cls):
                self.assertFalse(self._call_fg(cls=cls))

    def test_no_foreground_window(self):
        self.assertFalse(self._call_fg(hwnd=0))

    def test_missing_window_rect(self):
        self.assertFalse(self._call_fg(rect_none=True))

    def test_exceptions_are_swallowed(self):
        self.assertFalse(self._call_fg(fg_error=RuntimeError("boom")))
        self.assertFalse(self._call_fg(enum_error=RuntimeError("boom")))
        self.assertFalse(self._call_fg(hwnd=None))

    # ---- enable_dpi_awareness ---------------------------------------------

    def test_enable_dpi_awareness_prefers_per_monitor_v2(self):
        calls = []

        class FakeFunc:
            def __init__(self, name, result):
                self.name = name
                self.result = result
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                calls.append(self.name)
                return self.result

        fake = types.SimpleNamespace(
            user32=types.SimpleNamespace(
                SetProcessDpiAwarenessContext=FakeFunc("v2", 1),
                SetProcessDPIAware=FakeFunc("legacy", 1),
            ),
            shcore=types.SimpleNamespace(
                SetProcessDpiAwareness=FakeFunc("v1", 0)
            ),
        )
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(ctypes, "windll", fake, create=True):
            self.assertTrue(window.enable_dpi_awareness())
        self.assertEqual(calls, ["v2"])

    def test_enable_dpi_awareness_falls_back_to_per_monitor_v1(self):
        calls = []

        class FakeFunc:
            def __init__(self, name, result):
                self.name = name
                self.result = result

            def __call__(self, *args):
                calls.append(self.name)
                return self.result

        fake = types.SimpleNamespace(
            user32=types.SimpleNamespace(
                SetProcessDpiAwarenessContext=FakeFunc("v2", 0),
                SetProcessDPIAware=FakeFunc("legacy", 1),
            ),
            shcore=types.SimpleNamespace(
                SetProcessDpiAwareness=FakeFunc("v1", 0)
            ),
        )
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(ctypes, "windll", fake, create=True):
            self.assertTrue(window.enable_dpi_awareness())
        self.assertEqual(calls, ["v2", "v1"])

    def test_enable_dpi_awareness_falls_back_to_system_dpiaware(self):
        calls = []

        class FakeFunc:
            def __init__(self, name, result=None, error=None):
                self.name = name
                self.result = result
                self.error = error

            def __call__(self, *args):
                calls.append(self.name)
                if self.error is not None:
                    raise self.error
                return self.result

        fake = types.SimpleNamespace(
            user32=types.SimpleNamespace(
                SetProcessDpiAwarenessContext=FakeFunc(
                    "v2", error=AttributeError("missing")
                ),
                SetProcessDPIAware=FakeFunc("legacy", 1),
            ),
            shcore=types.SimpleNamespace(
                SetProcessDpiAwareness=FakeFunc("v1", -2147024891)
            ),
        )
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(ctypes, "windll", fake, create=True):
            self.assertTrue(window.enable_dpi_awareness())
        self.assertEqual(calls, ["v2", "v1", "legacy"])

    def test_enable_dpi_awareness_all_fail_returns_false(self):
        calls = []

        class FakeFunc:
            def __init__(self, name, result):
                self.name = name
                self.result = result

            def __call__(self, *args):
                calls.append(self.name)
                return self.result

        fake = types.SimpleNamespace(
            user32=types.SimpleNamespace(
                SetProcessDpiAwarenessContext=FakeFunc("v2", 0),
                SetProcessDPIAware=FakeFunc("legacy", 0),
            ),
            shcore=types.SimpleNamespace(
                SetProcessDpiAwareness=FakeFunc("v1", -2147024891)
            ),
        )
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(ctypes, "windll", fake, create=True):
            self.assertFalse(window.enable_dpi_awareness())
        self.assertEqual(calls, ["v2", "v1", "legacy"])

    def test_enable_dpi_awareness_without_windll_is_safe(self):
        with mock.patch.object(window, "_IS_WINDOWS", True):
            with mock.patch.object(ctypes, "windll", None, create=True):
                self.assertFalse(window.enable_dpi_awareness())
            empty = types.SimpleNamespace()
            with mock.patch.object(ctypes, "windll", empty, create=True):
                self.assertFalse(window.enable_dpi_awareness())

    # ---- dpi_for_window / system_dpi --------------------------------------

    def test_dpi_for_window_prefers_getdpiforwindow(self):
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(
                 window, "_try_get_dpi_for_window", return_value=144
             ) as get_dpi, \
             mock.patch.object(window, "_device_dpi") as device, \
             mock.patch.object(window, "system_dpi") as sys_dpi:
            self.assertEqual(window.dpi_for_window(123), 144)
            get_dpi.assert_called_once_with(123)
            device.assert_not_called()
            sys_dpi.assert_not_called()

    def test_dpi_for_window_falls_back_to_device_caps(self):
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(
                 window, "_try_get_dpi_for_window", return_value=0
             ) as get_dpi, \
             mock.patch.object(window, "_device_dpi", return_value=120) as device, \
             mock.patch.object(window, "system_dpi") as sys_dpi:
            self.assertEqual(window.dpi_for_window(123), 120)
            get_dpi.assert_called_once_with(123)
            device.assert_called_once_with(123)
            sys_dpi.assert_not_called()

    def test_dpi_for_window_final_fallback_is_96(self):
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(window, "_try_get_dpi_for_window", return_value=0), \
             mock.patch.object(window, "_device_dpi", return_value=0), \
             mock.patch.object(window, "_try_get_dpi_for_system", return_value=0):
            self.assertEqual(window.dpi_for_window(123), 96)

    def test_dpi_for_window_accepts_handle_and_zero(self):
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(
                 window, "_try_get_dpi_for_window", return_value=168
             ) as get_dpi, \
             mock.patch.object(window, "_device_dpi", return_value=120) as device:
            self.assertEqual(window.dpi_for_window(ctypes.c_void_p(77)), 168)
            get_dpi.assert_called_once_with(77)
            self.assertEqual(window.dpi_for_window(0), 120)
            device.assert_called_once_with(0)

    def test_system_dpi(self):
        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(
                 window, "_try_get_dpi_for_system", return_value=168
             ) as get_sys, \
             mock.patch.object(window, "_device_dpi") as device:
            self.assertEqual(window.system_dpi(), 168)
            get_sys.assert_called_once_with()
            device.assert_not_called()

        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(window, "_try_get_dpi_for_system", return_value=0), \
             mock.patch.object(window, "_device_dpi", return_value=120) as device:
            self.assertEqual(window.system_dpi(), 120)
            device.assert_called_once_with(0)

        with mock.patch.object(window, "_IS_WINDOWS", True), \
             mock.patch.object(window, "_try_get_dpi_for_system", return_value=0), \
             mock.patch.object(window, "_device_dpi", return_value=0):
            self.assertEqual(window.system_dpi(), 96)

    # ---- 真实 Win32 冒烟（非 Windows 自动跳过） ----------------------------

    def test_real_win32_smoke(self):
        if not window._IS_WINDOWS:
            self.skipTest("非 Windows 环境")
        self.assertIsInstance(window.enable_dpi_awareness(), bool)

        areas = window.list_work_areas()
        bounds = window.list_monitor_bounds()
        self.assertIsInstance(areas, list)
        self.assertIsInstance(bounds, list)
        if not areas:
            self.skipTest("当前会话没有可枚举的显示器")
        self.assertEqual(len(areas), len(bounds))
        for area in areas:
            self.assertEqual(len(area), 4)
            for value in area:
                self.assertIsInstance(value, int)
            self.assertGreater(area[2], area[0])
            self.assertGreater(area[3], area[1])
        for monitor in bounds:
            self.assertEqual(len(monitor), 4)
            self.assertGreater(monitor[2], monitor[0])
            self.assertGreater(monitor[3], monitor[1])

        self.assertIsInstance(window.foreground_covers_monitor(), bool)

        system = window.system_dpi()
        self.assertIsInstance(system, int)
        self.assertGreater(system, 0)
        dpi = window.dpi_for_window(0)
        self.assertIsInstance(dpi, int)
        self.assertGreater(dpi, 0)


if __name__ == "__main__":
    unittest.main()
