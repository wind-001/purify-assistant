"""拖拽几何、边缘吸附与速度估算。

纯标准库实现，不依赖 Tk 或 Win32，可直接在无界面环境下测试。
坐标约定与 Tk / Win32 一致：x 向右、y 向下，(x, y) 为窗口左上角。

显示器工作区既可用 :class:`Rect` 表示，也可用 Win32 RECT 风格的
``(left, top, right, bottom)`` 四元组表示；所有公共函数内部都会先经
:func:`monitors_from_work_areas` 规整。
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

__all__ = [
    "Rect",
    "SnapResult",
    "VelocityTracker",
    "rubber_band",
    "drag_position",
    "snap_position",
    "monitors_from_work_areas",
    "virtual_desktop_bounds",
]

# 模块级时钟引用，方便测试替换。
_monotonic = time.monotonic

_EDGE_LEFT = "left"
_EDGE_RIGHT = "right"
_CORNER_TOP_LEFT = "top-left"
_CORNER_TOP_RIGHT = "top-right"
_CORNER_BOTTOM_LEFT = "bottom-left"
_CORNER_BOTTOM_RIGHT = "bottom-right"


@dataclass(frozen=True)
class Rect:
    """轴对齐矩形，``(x, y)`` 为左上角，``width`` / ``height`` 为宽高。"""

    x: float = 0.0
    y: float = 0.0
    width: float = 0.0
    height: float = 0.0

    @property
    def left(self) -> float:
        return self.x

    @property
    def top(self) -> float:
        return self.y

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2.0

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2.0

    @property
    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    @property
    def ltrb(self) -> tuple[float, float, float, float]:
        """``(left, top, right, bottom)`` 形式。"""
        return (self.left, self.top, self.right, self.bottom)

    def as_tuple(self) -> tuple[float, float, float, float]:
        """``(x, y, width, height)`` 形式。"""
        return (self.x, self.y, self.width, self.height)

    def contains(self, x: Any, y: Optional[float] = None) -> bool:
        """判断点或矩形是否被包含（含边界）。

        - ``contains(px, py)`` / ``contains((px, py))``：判断点是否落在矩形内；
        - ``contains(other_rect)``：判断另一个矩形是否完整落在本矩形内。
        """
        if y is None:
            if isinstance(x, Rect):
                return self.contains_rect(x)
            try:
                px, py = x
            except (TypeError, ValueError):
                raise TypeError("contains() 需要 (x, y) 坐标或 Rect") from None
        else:
            px, py = x, y
        return bool(
            self.left <= px <= self.right and self.top <= py <= self.bottom
        )

    def contains_rect(self, other: "Rect") -> bool:
        """本矩形是否完整包含 ``other``（含边界）。"""
        return bool(
            other.left >= self.left
            and other.top >= self.top
            and other.right <= self.right
            and other.bottom <= self.bottom
        )

    def intersects(self, other: "Rect") -> bool:
        """两矩形是否有正面积重叠（仅边缘相贴不算）。"""
        return bool(
            self.left < other.right
            and other.left < self.right
            and self.top < other.bottom
            and other.top < self.bottom
        )

    def intersection_area(self, other: "Rect") -> float:
        """两矩形的重叠面积。"""
        width = min(self.right, other.right) - max(self.left, other.left)
        height = min(self.bottom, other.bottom) - max(self.top, other.top)
        if width <= 0 or height <= 0:
            return 0.0
        return width * height

    def translated(self, dx: float, dy: float) -> "Rect":
        """平移后得到的新矩形（不修改自身）。"""
        return Rect(self.x + dx, self.y + dy, self.width, self.height)

    def __contains__(self, item: Any) -> bool:
        return self.contains(item)


@dataclass(frozen=True)
class SnapResult:
    """``snap_position`` 的结果。

    - ``x`` / ``y``：吸附后窗口左上角的整数坐标；
    - ``edge``：停靠侧，``"left"`` / ``"right"``；无可用显示器时为 ``None``；
    - ``corner``：吸附到角落时为 ``"top-left"`` / ``"top-right"`` /
      ``"bottom-left"`` / ``"bottom-right"``，否则为 ``None``；
    - ``monitor``：所选显示器工作区 :class:`Rect`（无显示器时 ``None``）；
    - ``monitor_index``：所选显示器在规整后列表中的下标（无显示器时 -1）。
    """

    x: int
    y: int
    edge: Optional[str] = None
    corner: Optional[str] = None
    monitor: Optional[Rect] = None
    monitor_index: int = -1


# ---------------------------------------------------------------------------
# 数值与矩形规整
# ---------------------------------------------------------------------------


def _finite(value: Any, default: float = 0.0) -> float:
    """尽量转成有限 float，失败或非有限值返回 ``default``。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return float(default)
    return result if math.isfinite(result) else float(default)


def _clamp_int(value: int, low: int, high: int) -> int:
    if high < low:
        return low
    if value < low:
        return low
    if value > high:
        return high
    return value


def _coerce_rect(item: Any) -> Optional[Rect]:
    """把 Rect / Win32 LTRB 四元组 / dict / 矩形对象归一为 Rect；非法返回 None。"""
    rect: Optional[Rect] = None
    if isinstance(item, Rect):
        rect = item
    elif isinstance(item, Mapping):
        try:
            if all(k in item for k in ("left", "top", "right", "bottom")):
                left = item["left"]
                top = item["top"]
                rect = Rect(
                    left,
                    top,
                    item["right"] - left,
                    item["bottom"] - top,
                )
            elif all(k in item for k in ("x", "y", "width", "height")):
                rect = Rect(item["x"], item["y"], item["width"], item["height"])
        except (TypeError, ValueError):
            rect = None
    elif isinstance(item, (tuple, list)):
        if len(item) == 4:
            try:
                left, top, right, bottom = item
                rect = Rect(left, top, right - left, bottom - top)
            except (TypeError, ValueError):
                rect = None
    else:
        try:
            if all(hasattr(item, k) for k in ("left", "top", "right", "bottom")):
                left = item.left
                top = item.top
                rect = Rect(left, top, item.right - left, item.bottom - top)
            elif all(hasattr(item, k) for k in ("x", "y", "width", "height")):
                rect = Rect(item.x, item.y, item.width, item.height)
        except (TypeError, ValueError):
            rect = None
    if rect is None:
        return None

    # 统一成数值类型（保留 int，方便相等比较）。
    values = []
    try:
        for value in (rect.x, rect.y, rect.width, rect.height):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                values.append(float(value))
            else:
                values.append(value)
        rect = Rect(*values)
        if not all(
            math.isfinite(float(v))
            for v in (rect.x, rect.y, rect.width, rect.height)
        ):
            return None
        if rect.width <= 0 or rect.height <= 0:
            return None
    except (TypeError, ValueError):
        return None
    return rect


def _looks_like_single_rect(value: Any) -> bool:
    if isinstance(value, (Rect, Mapping)):
        return True
    if isinstance(value, (tuple, list)) and len(value) == 4:
        return all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in value
        )
    return False


def monitors_from_work_areas(work_areas: Any) -> list[Rect]:
    """把工作区列表规整为 :class:`Rect` 列表。

    元素可以是 :class:`Rect`、Win32 RECT 风格的 ``(left, top, right, bottom)``
    四元组、带 ``left/top/right/bottom`` 或 ``x/y/width/height`` 属性的对象/字典。
    宽高非正或无效的元素会被跳过；``None`` / 空输入返回空列表。
    """
    if work_areas is None:
        return []
    if _looks_like_single_rect(work_areas):
        items: Iterable[Any] = [work_areas]
    else:
        try:
            items = iter(work_areas)
        except TypeError:
            items = [work_areas]
    result: list[Rect] = []
    for item in items:
        rect = _coerce_rect(item)
        if rect is not None:
            result.append(rect)
    return result


def _bounds_of(rects: list[Rect]) -> Optional[Rect]:
    if not rects:
        return None
    left = min(r.left for r in rects)
    top = min(r.top for r in rects)
    right = max(r.right for r in rects)
    bottom = max(r.bottom for r in rects)
    return Rect(left, top, right - left, bottom - top)


def virtual_desktop_bounds(monitors: Iterable[Any]) -> Optional[Rect]:
    """所有显示器工作区并集的外接矩形（虚拟桌面边界）；无显示器返回 None。"""
    return _bounds_of(monitors_from_work_areas(monitors))


# ---------------------------------------------------------------------------
# 橡皮筋阻尼
# ---------------------------------------------------------------------------


def rubber_band(
    value: float,
    lower: float,
    upper: float,
    resistance: float = 0.28,
    max_overshoot: float = 64,
) -> float:
    """把 ``value`` 限制在 ``[lower, upper]``，越界部分按橡皮筋方式阻尼。

    - 区间内原样返回；
    - 越界量 ``d`` 被映射为 ``limit * tanh(resistance * d / limit)``：
      在边界处连续（导数为 ``resistance``），单调递增，且永远不超过
      ``lower - max_overshoot`` / ``upper + max_overshoot``；
    - ``resistance <= 0`` 或 ``max_overshoot <= 0`` 时退化为硬钳制；
    - ``lower > upper`` 时自动交换。
    """
    lower = _finite(lower, 0.0)
    upper = _finite(upper, 0.0)
    if lower > upper:
        lower, upper = upper, lower
    resistance = max(0.0, _finite(resistance, 0.0))
    limit = max(0.0, _finite(max_overshoot, 0.0))

    try:
        value = float(value)
    except (TypeError, ValueError):
        return lower
    if math.isnan(value):
        return lower

    if value == math.inf:
        return upper + (limit if resistance > 0.0 and limit > 0.0 else 0.0)
    if value == -math.inf:
        return lower - (limit if resistance > 0.0 and limit > 0.0 else 0.0)

    if value < lower:
        if resistance <= 0.0 or limit <= 0.0:
            return lower
        return lower - limit * math.tanh(resistance * (lower - value) / limit)
    if value > upper:
        if resistance <= 0.0 or limit <= 0.0:
            return upper
        return upper + limit * math.tanh(resistance * (value - upper) / limit)
    return value


def drag_position(
    target_x: float,
    target_y: float,
    width: float,
    height: float,
    monitors: Iterable[Any],
    resistance: float = 0.28,
    max_overshoot: float = 64,
) -> tuple[int, int]:
    """计算拖拽中窗口左上角应处的位置（整数坐标）。

    以所有显示器工作区的外接矩形作为虚拟桌面边界：窗口完整落在桌面内时
    原样跟随；拖出边界时用 :func:`rubber_band` 施加阻尼并限制最大越界。
    支持负坐标多屏。没有可用显示器时原样返回取整后的目标坐标。
    """
    target_x = _finite(target_x, 0.0)
    target_y = _finite(target_y, 0.0)
    width = max(0.0, _finite(width, 0.0))
    height = max(0.0, _finite(height, 0.0))

    bounds = _bounds_of(monitors_from_work_areas(monitors))
    if bounds is None:
        return int(round(target_x)), int(round(target_y))

    low_x, high_x = bounds.left, bounds.right - width
    if high_x < low_x:
        low_x = high_x = bounds.left
    low_y, high_y = bounds.top, bounds.bottom - height
    if high_y < low_y:
        low_y = high_y = bounds.top

    x = rubber_band(
        target_x, low_x, high_x, resistance=resistance, max_overshoot=max_overshoot
    )
    y = rubber_band(
        target_y, low_y, high_y, resistance=resistance, max_overshoot=max_overshoot
    )
    return int(round(x)), int(round(y))


# ---------------------------------------------------------------------------
# 速度跟踪
# ---------------------------------------------------------------------------


class VelocityTracker:
    """用最近约 ``window`` 秒（默认 100ms）的样本估算指针速度（px/s）。

    - ``add(x, y, t=None)``：``t=None`` 时用 ``time.monotonic()``，也可显式传秒；
      时间戳早于上一有效样本的调用会被忽略；同一时间戳重复 add 会覆盖最新样本。
    - ``velocity(now=None)``：返回 ``(vx, vy)``。只取 ``[now - window, now]``
      内的样本，首尾两点求位移/时间；样本不足两个返回 ``(0.0, 0.0)``。
      若所有 add 都使用自动时钟，``now`` 默认取当前 ``monotonic()``（松手前停顿
      超过窗口后速度自然归零）；若最后一个是显式时间戳，``now`` 默认取最新样本
      时间（方便无时钟依赖的测试）。
    - ``reset()``：清空全部样本。
    """

    def __init__(self, window: float = 0.1, max_samples: int = 512) -> None:
        self.window = max(1e-3, _finite(window, 0.1))
        self._samples: deque[tuple[float, float, float]] = deque(
            maxlen=max(2, int(_finite(max_samples, 512)))
        )
        self._auto_time = True

    def __len__(self) -> int:
        return len(self._samples)

    def reset(self) -> None:
        """清空样本与时钟状态。"""
        self._samples.clear()
        self._auto_time = True

    def add(self, x: float, y: float, t: Optional[float] = None) -> None:
        """追加一个采样点。"""
        auto = t is None
        stamp = _monotonic() if auto else float(t)
        px = float(x)
        py = float(y)
        if not (
            math.isfinite(stamp) and math.isfinite(px) and math.isfinite(py)
        ):
            return
        if self._samples:
            last_t = self._samples[-1][0]
            if stamp < last_t:
                return  # 乱序样本直接丢弃
            if stamp == last_t:
                self._samples[-1] = (stamp, px, py)
                self._auto_time = auto
                return
        self._samples.append((stamp, px, py))
        self._auto_time = auto

        # 只保留少量历史，避免长时间拖拽让内存增长。
        cutoff = stamp - max(self.window * 2.0, 0.25)
        while len(self._samples) > 1 and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def velocity(self, now: Optional[float] = None) -> tuple[float, float]:
        """返回最近约 100ms 内的平均速度 ``(vx, vy)``，单位 px/s。"""
        if len(self._samples) < 2:
            return (0.0, 0.0)
        if now is None:
            if self._auto_time:
                current = _monotonic()
            else:
                current = self._samples[-1][0]
        else:
            current = float(now)
        if not math.isfinite(current):
            return (0.0, 0.0)

        start = current - self.window - 1e-9
        end = current + 1e-9
        recent = [s for s in self._samples if start <= s[0] <= end]
        if len(recent) < 2:
            return (0.0, 0.0)
        oldest, newest = recent[0], recent[-1]
        dt = newest[0] - oldest[0]
        if dt <= 1e-9:
            return (0.0, 0.0)
        return (
            (newest[1] - oldest[1]) / dt,
            (newest[2] - oldest[2]) / dt,
        )


# ---------------------------------------------------------------------------
# 边缘 / 角落吸附
# ---------------------------------------------------------------------------


def _overflow_limits(low: float, high: float, size: float) -> tuple[int, int]:
    """返回整数左上角坐标的合法范围 [min_pos, max_pos]。"""
    min_pos = int(math.ceil(low))
    max_pos = int(math.floor(high - size))
    if max_pos < min_pos:
        return min_pos, min_pos
    return min_pos, max_pos


def _snap_margin(low: float, high: float, size: float, margin: float) -> float:
    """停靠边距；剩余空间装不下两侧边距时自动折半，保证仍在工作区内。"""
    if margin <= 0.0:
        return 0.0
    free = high - low - size
    if free <= 0.0:
        return 0.0
    return min(margin, free / 2.0)


def _overlap_area(a: Rect, b: Rect) -> float:
    width = min(a.right, b.right) - max(a.left, b.left)
    height = min(a.bottom, b.bottom) - max(a.top, b.top)
    if width <= 0 or height <= 0:
        return 0.0
    return width * height


def _point_distance_to_rect(px: float, py: float, rect: Rect) -> float:
    dx = max(rect.left - px, 0.0, px - rect.right)
    dy = max(rect.top - py, 0.0, py - rect.bottom)
    return math.hypot(dx, dy)


def _contains_half_open(rect: Rect, px: float, py: float) -> bool:
    return rect.left <= px < rect.right and rect.top <= py < rect.bottom


def _select_monitor_index(window_rect: Rect, monitors: list[Rect]) -> int:
    """选窗口所属显示器：重叠面积最大 → 中心落在其内 → 距离最近。"""
    cx, cy = window_rect.center
    best_index = 0
    best_key = None
    for index, monitor in enumerate(monitors):
        key = (
            _overlap_area(window_rect, monitor),
            1 if _contains_half_open(monitor, cx, cy) else 0,
            -_point_distance_to_rect(cx, cy, monitor),
        )
        if best_key is None or key > best_key:
            best_key = key
            best_index = index
    return best_index


def snap_position(
    x: float,
    y: float,
    width: float,
    height: float,
    monitors: Iterable[Any],
    velocity: tuple[float, float] = (0.0, 0.0),
    margin: int = 16,
    fling_speed: float = 650,
    corner_zone: int = 96,
) -> SnapResult:
    """松手后计算悬浮窗口的吸附位置。

    规则：
    1. 先按重叠面积选出窗口所属的工作区（支持负坐标多屏）；
    2. 水平方向：``vx`` 达到 ``fling_speed`` 时沿速度方向甩向右边 / 左边，
       否则停靠到离窗口中心更近的一侧（正好居中时取左边）；
    3. 垂直方向：``vy`` 达到 ``fling_speed`` 时甩向底边 / 顶边；否则窗口最近
       水平边到工作区顶 / 底边的距离不超过 ``corner_zone`` 时停靠到该角
       （负距离即已拖出边界，同样算靠近）。垂直甩动或近角时结果落在角落，
       ``corner`` 形如 ``"top-left"``；其余情况保持当前 y（只钳制进工作区）；
    4. 停靠边与角落的 ``margin`` 不超过剩余空间的一半，最终坐标保证整数且
       落在所选工作区内（窗口比工作区还大时贴左上角）。
    """
    x = _finite(x, 0.0)
    y = _finite(y, 0.0)
    width = max(0.0, _finite(width, 0.0))
    height = max(0.0, _finite(height, 0.0))
    monitors_list = monitors_from_work_areas(monitors)
    if not monitors_list:
        return SnapResult(int(round(x)), int(round(y)), None, None, None, -1)

    try:
        raw_vx, raw_vy = velocity
    except (TypeError, ValueError):
        raw_vx, raw_vy = 0.0, 0.0
    vx = _finite(raw_vx, 0.0)
    vy = _finite(raw_vy, 0.0)
    margin = max(0.0, _finite(margin, 0.0))
    fling_speed = max(0.0, _finite(fling_speed, 0.0))
    corner_zone = max(0.0, _finite(corner_zone, 0.0))

    window_rect = Rect(x, y, width, height)
    index = _select_monitor_index(window_rect, monitors_list)
    monitor = monitors_list[index]

    min_x, max_x = _overflow_limits(monitor.left, monitor.right, width)
    min_y, max_y = _overflow_limits(monitor.top, monitor.bottom, height)
    margin_x = _snap_margin(monitor.left, monitor.right, width, margin)
    margin_y = _snap_margin(monitor.top, monitor.bottom, height, margin)

    # 1) 左右侧：速度够快按方向，否则就近（居中时取左）。
    if vx > 0.0 and vx >= fling_speed:
        side = _EDGE_RIGHT
    elif vx < 0.0 and vx <= -fling_speed:
        side = _EDGE_LEFT
    else:
        side = _EDGE_LEFT if window_rect.center_x <= monitor.center_x else _EDGE_RIGHT

    if side == _EDGE_LEFT:
        snap_x = _clamp_int(int(round(monitor.left + margin_x)), min_x, max_x)
    else:
        snap_x = _clamp_int(int(round(monitor.right - width - margin_x)), min_x, max_x)

    # 2) 垂直方向：高速甩动直达顶/底，或窗口近水平边时进角落区。
    vertical: Optional[str] = None
    if vy < 0.0 and vy <= -fling_speed:
        vertical = "top"
    elif vy > 0.0 and vy >= fling_speed:
        vertical = "bottom"
    else:
        top_gap = window_rect.top - monitor.top
        bottom_gap = monitor.bottom - window_rect.bottom
        if top_gap <= corner_zone or bottom_gap <= corner_zone:
            vertical = "top" if top_gap <= bottom_gap else "bottom"

    if vertical is None:
        snap_y = _clamp_int(int(round(y)), min_y, max_y)
        return SnapResult(snap_x, snap_y, side, None, monitor, index)

    if vertical == "top":
        snap_y = _clamp_int(int(round(monitor.top + margin_y)), min_y, max_y)
        corner = _CORNER_TOP_LEFT if side == _EDGE_LEFT else _CORNER_TOP_RIGHT
    else:
        snap_y = _clamp_int(
            int(round(monitor.bottom - height - margin_y)), min_y, max_y
        )
        corner = _CORNER_BOTTOM_LEFT if side == _EDGE_LEFT else _CORNER_BOTTOM_RIGHT
    return SnapResult(snap_x, snap_y, side, corner, monitor, index)
