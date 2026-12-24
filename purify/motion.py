"""Purify 集中式 Motion System。

设计目标
--------
* 零 Tk 依赖：只依赖标准库，可在无显示环境导入与单测。
* 物理真实：SpringValue 使用阻尼谐振子的解析解，任意 dt 都不会发散。
* 可中断：set_target() 只改目标，保留当前 value 与 velocity，动画可无缝反转/重定向。
* 单一 ticker：MotionScheduler 同一时刻最多只挂一个 root.after 回调，无任务时不占用事件循环。
* 故障隔离：单个回调抛异常只会终止该任务，其余任务照常运行。

主要 API
--------
* ``SPRINGS`` / ``SpringSpec`` / ``SpringValue``：弹簧令牌与可步进的弹簧值。
* ``EASINGS`` / ``CubicBezier``：纯 Python 缓动曲线（含 emphasized = cubic-bezier(0.2, 0, 0, 1)）。
* ``EFFECTS`` / ``EffectSpec``：集中式时长/缓动令牌。
* ``MotionScheduler`` / ``MotionHandle``：Tk 友好的单 ticker 调度器。
* ``MotionPreferences`` / ``detect_preferences()``：减弱动态效果 / 高对比度偏好探测。
"""

from __future__ import annotations

import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Dict, Mapping, Optional, Union

__all__ = [
    "SPRINGS",
    "SpringSpec",
    "SpringValue",
    "EASINGS",
    "CubicBezier",
    "EFFECTS",
    "EffectSpec",
    "TIMING",
    "IMMEDIATE_RESPONSE",
    "TK_TICKER_FPS",
    "MotionScheduler",
    "MotionHandle",
    "MotionPreferences",
    "detect_preferences",
    "ENV_REDUCED_MOTION",
]

LOGGER = logging.getLogger(__name__)

EasingFn = Callable[[float], float]
ENV_REDUCED_MOTION = "PURIFY_REDUCED_MOTION"

# 默认收敛阈值：标量动效（0..1）下约 0.1% 的位置误差 / 每秒 2% 的速度。
DEFAULT_REST_VALUE = 0.001
DEFAULT_REST_VELOCITY = 0.02


def _finite_float(value: Any, name: str) -> float:
    """转成 float 并确保是有限数值。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise TypeError(f"{name} 必须是数值") from None
    if not math.isfinite(result):
        raise ValueError(f"{name} 必须是有限数值")
    return result


# ---------------------------------------------------------------------------
# 缓动曲线
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CubicBezier:
    """CSS cubic-bezier(x1, y1, x2, y2) 的纯 Python 实现。

    端点固定为 (0, 0) 与 (1, 1)，控制点为 (x1, y1)、(x2, y2)。
    输入 progress 会被夹到 [0, 1]；给定 progress 先解 x(u) = progress，
    再返回 y(u)。y 允许超出 [0, 1]，用于过冲曲线。
    """

    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self) -> None:
        for name in ("x1", "y1", "x2", "y2"):
            value = _finite_float(getattr(self, name), name)
            object.__setattr__(self, name, value)
        if not (0.0 <= self.x1 <= 1.0 and 0.0 <= self.x2 <= 1.0):
            raise ValueError("cubic-bezier 的 x1/x2 必须在 [0, 1] 内")

    @staticmethod
    def _sample(u: float, p1: float, p2: float) -> float:
        """端点 0/1、控制点 p1/p2 的一维三次贝塞尔。"""
        inv = 1.0 - u
        return 3.0 * inv * inv * u * p1 + 3.0 * inv * u * u * p2 + u * u * u

    @staticmethod
    def _derivative(u: float, p1: float, p2: float) -> float:
        inv = 1.0 - u
        return (
            3.0 * inv * inv * p1
            + 6.0 * inv * u * (p2 - p1)
            + 3.0 * u * u * (1.0 - p2)
        )

    def __call__(self, t: float) -> float:
        t = float(t)
        if not math.isfinite(t):
            raise ValueError("缓动进度必须是有限数值")
        if t <= 0.0:
            return 0.0
        if t >= 1.0:
            return 1.0

        # 1) Newton-Raphson 快速求解 x(u) = t
        u = t
        converged = False
        for _ in range(8):
            err = self._sample(u, self.x1, self.x2) - t
            if abs(err) < 1e-8:
                converged = True
                break
            slope = self._derivative(u, self.x1, self.x2)
            if abs(slope) < 1e-9:
                break
            candidate = u - err / slope
            if not (0.0 < candidate < 1.0):
                break
            u = candidate
        if not converged:
            err = self._sample(u, self.x1, self.x2) - t
            if abs(err) >= 1e-8:
                # 2) 二分兜底，保证任意合法控制点都收敛
                lo, hi = 0.0, 1.0
                u = t
                for _ in range(48):
                    err = self._sample(u, self.x1, self.x2) - t
                    if abs(err) < 1e-8:
                        break
                    if err < 0.0:
                        lo = u
                    else:
                        hi = u
                    u = (lo + hi) * 0.5

        return self._sample(u, self.y1, self.y2)


def _linear(t: float) -> float:
    t = float(t)
    if t <= 0.0:
        return 0.0
    if t >= 1.0:
        return 1.0
    return t


EASINGS: Dict[str, EasingFn] = {
    "linear": _linear,
    # Material 风格强调曲线：快速起步、长尾柔和收束
    "emphasized": CubicBezier(0.2, 0.0, 0.0, 1.0),
    "ease_in": CubicBezier(0.4, 0.0, 1.0, 1.0),
    "ease_out": CubicBezier(0.0, 0.0, 0.2, 1.0),
    "ease_in_out": CubicBezier(0.4, 0.0, 0.2, 1.0),
    # 带轻微回弹的收尾，用于吸附/弹出类效果
    "overshoot": CubicBezier(0.34, 1.56, 0.64, 1.0),
}


# ---------------------------------------------------------------------------
# 弹簧
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpringSpec:
    """阻尼弹簧令牌（质量归一化前的物理参数）。

    stiffness 为劲度系数 k，damping_ratio 为阻尼比 ζ，mass 为质量 m。
    固有频率 ω = sqrt(k / m)，阻尼系数 c = 2 ζ sqrt(k m)。
    """

    name: str
    stiffness: float
    damping_ratio: float
    mass: float = 1.0

    def __post_init__(self) -> None:
        stiffness = _finite_float(self.stiffness, "stiffness")
        damping_ratio = _finite_float(self.damping_ratio, "damping_ratio")
        mass = _finite_float(self.mass, "mass")
        if stiffness <= 0.0:
            raise ValueError("stiffness 必须大于 0")
        if damping_ratio <= 0.0:
            raise ValueError("damping_ratio 必须大于 0")
        if mass <= 0.0:
            raise ValueError("mass 必须大于 0")
        object.__setattr__(self, "stiffness", stiffness)
        object.__setattr__(self, "damping_ratio", damping_ratio)
        object.__setattr__(self, "mass", mass)

    @property
    def omega(self) -> float:
        """无阻尼固有角频率（rad/s）。"""
        return math.sqrt(self.stiffness / self.mass)

    @property
    def damping(self) -> float:
        """粘性阻尼系数 c。"""
        return 2.0 * self.damping_ratio * math.sqrt(self.stiffness * self.mass)


SPRINGS: Dict[str, SpringSpec] = {
    # 快速、无过冲：适合贴边、按压反馈等即时操作
    # ω=40 rad/s：0.12→1 的视觉过渡约 100ms，状态在 ~230ms 内完全收敛
    "snappy": SpringSpec("snappy", stiffness=1600.0, damping_ratio=1.0),
    # 中速、无过冲：适合面板展开/数据盘滑动等主要过渡
    # ω=30 rad/s：整段 0→1 在 ~310ms 内收敛，落在面板 180–320ms 预算内
    "standard": SpringSpec("standard", stiffness=900.0, damping_ratio=1.0),
    # 欠阻尼：约 16% 的轻微过冲，带回弹的手感
    "bouncy": SpringSpec("bouncy", stiffness=600.0, damping_ratio=0.55),
}


def _resolve_spring(spec: Union[SpringSpec, str, None]) -> SpringSpec:
    if spec is None:
        return SPRINGS["standard"]
    if isinstance(spec, SpringSpec):
        return spec
    if isinstance(spec, str):
        try:
            return SPRINGS[spec]
        except KeyError:
            raise KeyError(
                f"未知弹簧 {spec!r}；可用: {', '.join(sorted(SPRINGS))}"
            ) from None
    raise TypeError("spec 必须是 SpringSpec、SPRINGS 中的名称或 None")


def _resolve_effect(effect: Union["EffectSpec", str]) -> "EffectSpec":
    if isinstance(effect, EffectSpec):
        return effect
    if isinstance(effect, str):
        try:
            return EFFECTS[effect]
        except KeyError:
            raise KeyError(
                f"未知动效 {effect!r}；可用: {', '.join(EFFECTS)}"
            ) from None
    raise TypeError("effect 必须是 EffectSpec 或 EFFECTS 中的名称")


class SpringValue:
    """一个可步进、可重定向的标量弹簧。

    使用阻尼谐振子的解析解推进：

        x'' + 2 ζ ω x' + ω² x = 0,   x = value - target

    因此无论 dt 多大都不会数值发散；set_target() 只替换 target，
    value 与 velocity 原样保留，实现自然的打断/重定向/反向。

    Parameters
    ----------
    value:
        初始值。
    spec:
        SpringSpec 或 SPRINGS 中的名称，默认 ``SPRINGS["standard"]``。
    velocity:
        初始速度（单位/秒）。
    target:
        目标值；默认等于初始 value（初始即 settled）。
    rest_value / rest_velocity:
        收敛判据：|value - target| <= rest_value 且 |velocity| <= rest_velocity
        时视为 settled，并精确吸附到 target、速度归零。
    """

    __slots__ = (
        "spec",
        "value",
        "velocity",
        "target",
        "rest_value",
        "rest_velocity",
        "name",
    )

    def __init__(
        self,
        value: float = 0.0,
        spec: Union[SpringSpec, str, None] = None,
        *,
        velocity: float = 0.0,
        target: Optional[float] = None,
        rest_value: Optional[float] = None,
        rest_velocity: Optional[float] = None,
        name: Optional[str] = None,
    ) -> None:
        self.spec = _resolve_spring(spec)
        self.value = _finite_float(value, "value")
        self.velocity = _finite_float(velocity, "velocity")
        self.target = (
            self.value if target is None else _finite_float(target, "target")
        )
        self.rest_value = _finite_float(
            DEFAULT_REST_VALUE if rest_value is None else rest_value, "rest_value"
        )
        self.rest_velocity = _finite_float(
            DEFAULT_REST_VELOCITY if rest_velocity is None else rest_velocity,
            "rest_velocity",
        )
        if self.rest_value < 0.0 or self.rest_velocity < 0.0:
            raise ValueError("rest_value / rest_velocity 不能为负数")
        self.name = name

    # -- 状态 -------------------------------------------------------------

    @property
    def settled(self) -> bool:
        """是否已收敛（位置与速度都在阈值内）。"""
        return (
            abs(self.value - self.target) <= self.rest_value
            and abs(self.velocity) <= self.rest_velocity
        )

    @property
    def error(self) -> float:
        """剩余距离 target - value。"""
        return self.target - self.value

    # -- 控制 -------------------------------------------------------------

    def set_target(self, target: float) -> None:
        """重定向目标，保留当前 value 与 velocity。"""
        self.target = _finite_float(target, "target")

    def snap(self, target: Optional[float] = None) -> float:
        """立即到位：速度归零。

        * ``snap()``：跳到当前 target；
        * ``snap(x)``：把 target 与 value 都设为 x（等价于瞬移后停住）。
        """
        if target is not None:
            self.target = _finite_float(target, "target")
        self.value = self.target
        self.velocity = 0.0
        return self.value

    def step(self, dt: float) -> float:
        """推进 dt 秒并返回新的 value。dt <= 0 时状态不变。"""
        dt = _finite_float(dt, "dt")
        if dt <= 0.0:
            return self.value
        if self.settled:
            self.value = self.target
            self.velocity = 0.0
            return self.value

        x0 = self.value - self.target
        v0 = self.velocity
        omega = self.spec.omega
        zeta = self.spec.damping_ratio
        t = dt

        if abs(zeta - 1.0) < 1e-6:
            # 临界阻尼：x(t) = (x0 + (v0 + ω x0) t) e^{-ω t}
            decay = math.exp(-omega * t)
            b = v0 + omega * x0
            x = (x0 + b * t) * decay
            v = (v0 - omega * b * t) * decay
        elif zeta < 1.0:
            # 欠阻尼：衰减振荡
            wd = omega * math.sqrt(1.0 - zeta * zeta)
            decay = math.exp(-zeta * omega * t)
            cos_t = math.cos(wd * t)
            sin_t = math.sin(wd * t)
            b = (v0 + zeta * omega * x0) / wd
            x = decay * (x0 * cos_t + b * sin_t)
            v = decay * (
                v0 * cos_t
                - (zeta * omega * v0 + omega * omega * x0) / wd * sin_t
            )
        else:
            # 过阻尼：两个实指数项
            gamma = omega * math.sqrt(zeta * zeta - 1.0)
            r1 = -zeta * omega + gamma
            r2 = -zeta * omega - gamma
            e1 = math.exp(r1 * t)
            e2 = math.exp(r2 * t)
            a = (v0 - x0 * r2) / (r1 - r2)
            b = x0 - a
            x = a * e1 + b * e2
            v = a * r1 * e1 + b * r2 * e2

        self.value = self.target + x
        self.velocity = v
        if self.settled:
            self.value = self.target
            self.velocity = 0.0
        return self.value

    def __repr__(self) -> str:
        return (
            f"SpringValue(value={self.value!r}, velocity={self.velocity!r}, "
            f"target={self.target!r}, spec={self.spec.name!r})"
        )


# ---------------------------------------------------------------------------
# 动效令牌
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EffectSpec:
    """一次时长型动效的令牌：时长（毫秒）+ 缓动。"""

    name: str
    duration_ms: float
    easing: Union[str, EasingFn] = "linear"

    def __post_init__(self) -> None:
        duration = _finite_float(self.duration_ms, "duration_ms")
        if duration < 0.0:
            raise ValueError("duration_ms 不能为负数")
        object.__setattr__(self, "duration_ms", duration)
        if isinstance(self.easing, str):
            if self.easing not in EASINGS:
                raise ValueError(
                    f"未知缓动 {self.easing!r}；可用: {', '.join(EASINGS)}"
                )
        elif not callable(self.easing):
            raise TypeError("easing 必须是 EASINGS 中的名称或可调用对象")

    @property
    def duration(self) -> float:
        """时长（秒）。"""
        return self.duration_ms / 1000.0

    @property
    def curve(self) -> EasingFn:
        """解析后的缓动函数。"""
        if callable(self.easing):
            return self.easing
        return EASINGS[self.easing]

    def ease(self, progress: float) -> float:
        """把线性进度 [0, 1] 映射为缓动后的进度。"""
        p = _finite_float(progress, "progress")
        if p <= 0.0:
            p = 0.0
        elif p >= 1.0:
            p = 1.0
        return float(self.curve(p))


EFFECTS: Dict[str, EffectSpec] = {
    # 微交互：悬停高亮、按压反馈
    "micro": EffectSpec("micro", 90.0, "ease_out"),
    # 快速状态切换：按钮/开关/小图标
    "fast": EffectSpec("fast", 160.0, "emphasized"),
    # 面板开合：较大的布局过渡
    "panel": EffectSpec("panel", 280.0, "emphasized"),
    # 吸附/回弹：贴边与落位
    "snap": EffectSpec("snap", 220.0, "emphasized"),
    # 列表逐项入场时相邻条目的启动间隔（间隔本身无缓动，仍统一挂强调曲线令牌）
    "stagger": EffectSpec("stagger", 36.0, "emphasized"),
    # 提示气泡出现
    "tooltip": EffectSpec("tooltip", 120.0, "ease_out"),
    # 轻提示出现/消失
    "toast": EffectSpec("toast", 260.0, "emphasized"),
}


# 非动画类等待/节流常量（毫秒），集中管理以免 UI 散落硬编码。
# 只读：任何写入都会抛 TypeError，避免运行时被意外改写。
TIMING: Mapping[str, int] = MappingProxyType(
    {
        "tooltip_delay": 550,      # 悬停多久后显示提示
        "tooltip_hold": 3600,      # 提示显示后停留多久
        "toast_hold": 1800,        # 轻提示停留时长
        "confirm": 3000,           # 危险操作确认倒计时
        "drag_threshold": 6,       # 移动超过该距离才算拖拽（否则视为点击）
        "poll_ms": 120,            # 进程/状态轮询间隔
        "fullscreen_poll": 1200,   # 全屏覆盖检测间隔
        "focus_out_check": 90,     # 面板失焦后的确认延迟（等待焦点落定）
        "petal_tick": 33,          # 落花装饰约 30fps；仅面板可见时运行
        "tray_poll_ms": 60,        # 最小化到托盘时轮询托盘动作队列
    }
)

# 悬停/按压进入时先同步应用的最小归一化步进：保证鼠标一进入就有可见反馈，
# 弹簧再从该值连续接管，不会出现“先动了一下又退回”的抖动。
IMMEDIATE_RESPONSE = 0.12

# Windows 上 Tk 的 after() 受 ~15.6ms 系统计时粒度约束：预约 17ms（60Hz）会
# 错过一个 tick 落到 ~31ms（约 32fps）。改为预约 14ms（≈70Hz）可稳定命中
# 每个 ~15.6ms tick，实测约 60–64fps；弹簧/缓动仍按真实 dt 推进，时长不变。
TK_TICKER_FPS = 70


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------


class _Job:
    __slots__ = (
        "id",
        "kind",
        "spring",
        "effect",
        "easing",
        "duration",
        "elapsed",
        "on_frame",
        "on_done",
        "immediate",
        "active",
        "cancelled",
        "finished",
        "failed",
    )

    def __init__(self) -> None:
        self.id = 0
        self.kind = "spring"
        self.spring: Optional[SpringValue] = None
        self.effect: Optional[EffectSpec] = None
        self.easing: Optional[EasingFn] = None
        self.duration = 0.0
        self.elapsed = 0.0
        self.on_frame: Optional[Callable[..., Any]] = None
        self.on_done: Optional[Callable[[], Any]] = None
        self.immediate = False
        self.active = True
        self.cancelled = False
        self.finished = False
        self.failed = False


class MotionHandle:
    """track() / play() 返回的任务句柄。"""

    __slots__ = ("_scheduler", "_job")

    def __init__(self, scheduler: "MotionScheduler", job: _Job) -> None:
        self._scheduler = scheduler
        self._job = job

    @property
    def id(self) -> int:
        return self._job.id

    @property
    def active(self) -> bool:
        """任务是否仍在调度中。"""
        return self._job.active

    @property
    def cancelled(self) -> bool:
        """是否被 cancel() 取消。"""
        return self._job.cancelled

    @property
    def finished(self) -> bool:
        """是否自然完成（包括 on_done 已执行）。"""
        return self._job.finished

    @property
    def failed(self) -> bool:
        """是否因回调抛异常而终止。"""
        return self._job.failed

    def cancel(self) -> None:
        """取消任务；幂等，已结束的任务无副作用。取消不会触发 on_done。"""
        self._scheduler._cancel_job(self._job)

    def __repr__(self) -> str:
        state = "active"
        if self._job.cancelled:
            state = "cancelled"
        elif self._job.failed:
            state = "failed"
        elif self._job.finished:
            state = "finished"
        return f"MotionHandle(id={self._job.id}, kind={self._job.kind}, state={state})"


class MotionScheduler:
    """单 ticker 的 Tk 动效调度器。

    ``root`` 只需提供 ``after(ms, callback) -> id`` 与 ``after_cancel(id)``；
    官方 ``tkinter.Misc`` 与测试用假 root 都满足。本模块不 import tkinter。

    * 同一时刻最多挂一个 ``root.after`` 回调；无任务时不再 after。
    * 每帧使用注入的 ``clock``（默认 time.perf_counter）测量真实 dt，
      并夹到 ``max_dt``（默认 0.1s），避免主线程卡顿后动画瞬移。
    * 单个任务回调抛异常只会终止该任务（不触发其 on_done），
      其余任务继续；异常通过 ``on_error`` 或 logging 上报。

    回调约定
    --------
    * ``track(spring, on_frame, on_done=None)``：每帧 ``on_frame(spring.value)``；
      弹簧 settled 后先发最后一帧再调用 ``on_done()``。
    * ``play(effect, on_frame, on_done=None)``：每帧
      ``on_frame(eased_progress)``（0..1，末帧精确为 1.0），随后 ``on_done()``。
    * 传入 ``reduced_motion=True`` 时，任务在下一次 tick 直接到达终态，
      因此回调仍在事件循环中执行，不会在 track()/play() 内同步重入。
    """

    def __init__(
        self,
        root: Any,
        fps: float = 60,
        *,
        clock: Optional[Callable[[], float]] = None,
        reduced_motion: bool = False,
        max_dt: float = 0.1,
        on_error: Optional[Callable[[BaseException], Any]] = None,
    ) -> None:
        fps = _finite_float(fps, "fps")
        if fps <= 0.0:
            raise ValueError("fps 必须大于 0")
        max_dt = _finite_float(max_dt, "max_dt")
        if max_dt <= 0.0:
            raise ValueError("max_dt 必须大于 0")
        if on_error is not None and not callable(on_error):
            raise TypeError("on_error 必须可调用或 None")

        self.root = root
        self.fps = fps
        self.frame_ms = max(1, int(round(1000.0 / fps)))
        self.max_dt = max_dt
        self.reduced_motion = bool(reduced_motion)
        self._interval = 1.0 / fps
        self._clock = time.perf_counter if clock is None else clock
        self._on_error = on_error
        self._jobs: Dict[int, _Job] = {}
        self._next_job_id = 1
        self._ticker_id: Any = None
        self._last_time: Optional[float] = None

    # -- 只读状态 ---------------------------------------------------------

    @property
    def active_count(self) -> int:
        """当前活跃任务数。"""
        return len(self._jobs)

    @property
    def ticker_scheduled(self) -> bool:
        """是否已挂起下一帧回调。"""
        return self._ticker_id is not None

    # -- 注册任务 ---------------------------------------------------------

    def track(
        self,
        spring: SpringValue,
        on_frame: Callable[[float], Any],
        on_done: Optional[Callable[[], Any]] = None,
    ) -> MotionHandle:
        """每帧推进 ``spring`` 并回调 ``on_frame(spring.value)``，直至 settled。"""
        if not isinstance(spring, SpringValue):
            raise TypeError("spring 必须是 SpringValue")
        if not callable(on_frame):
            raise TypeError("on_frame 必须可调用")
        if on_done is not None and not callable(on_done):
            raise TypeError("on_done 必须可调用或 None")
        job = self._new_job("spring", on_frame, on_done)
        job.spring = spring
        self._jobs[job.id] = job
        self._ensure_ticker()
        return MotionHandle(self, job)

    def play(
        self,
        effect: Union[EffectSpec, str],
        on_frame: Callable[[float], Any],
        on_done: Optional[Callable[[], Any]] = None,
    ) -> MotionHandle:
        """按 ``effect`` 的时长/缓动播放一次动画并回调 ``on_frame(eased)``。"""
        if not callable(on_frame):
            raise TypeError("on_frame 必须可调用")
        if on_done is not None and not callable(on_done):
            raise TypeError("on_done 必须可调用或 None")
        spec = _resolve_effect(effect)
        job = self._new_job("effect", on_frame, on_done)
        job.effect = spec
        job.easing = spec.curve
        job.duration = spec.duration
        self._jobs[job.id] = job
        self._ensure_ticker()
        return MotionHandle(self, job)

    def cancel_all(self) -> None:
        """取消所有任务（不触发 on_done）。"""
        for job in list(self._jobs.values()):
            self._cancel_job(job)

    # -- 内部 -------------------------------------------------------------

    def _new_job(
        self,
        kind: str,
        on_frame: Callable[..., Any],
        on_done: Optional[Callable[[], Any]],
    ) -> _Job:
        job = _Job()
        job.id = self._next_job_id
        self._next_job_id += 1
        job.kind = kind
        job.on_frame = on_frame
        job.on_done = on_done
        job.immediate = bool(self.reduced_motion)
        return job

    def _ensure_ticker(self) -> None:
        if self._ticker_id is not None or not self._jobs:
            return
        try:
            self._ticker_id = self.root.after(self.frame_ms, self._tick)
        except Exception as exc:  # root 已销毁等
            self._ticker_id = None
            self._report_error(exc)

    def _stop_ticker_if_idle(self) -> None:
        if self._jobs:
            return
        ticker_id = self._ticker_id
        self._ticker_id = None
        self._last_time = None
        if ticker_id is not None:
            try:
                self.root.after_cancel(ticker_id)
            except Exception as exc:
                self._report_error(exc)

    def _cancel_job(self, job: _Job) -> None:
        if not job.active:
            return
        self._jobs.pop(job.id, None)
        job.active = False
        job.cancelled = True
        self._stop_ticker_if_idle()

    def _complete_job(self, job: _Job) -> None:
        if job.id not in self._jobs:
            return
        del self._jobs[job.id]
        job.active = False
        job.finished = True
        callback = job.on_done
        if callback is not None:
            try:
                callback()
            except Exception as exc:
                job.failed = True
                self._report_error(exc)
        self._stop_ticker_if_idle()

    def _fail_job(self, job: _Job, exc: BaseException) -> None:
        was_active = job.id in self._jobs
        self._jobs.pop(job.id, None)
        job.active = False
        job.failed = True
        if was_active or not job.finished:
            self._report_error(exc)
        self._stop_ticker_if_idle()

    def _invoke(self, job: _Job, fn: Callable[..., Any], *args: Any) -> bool:
        try:
            fn(*args)
        except Exception as exc:
            self._fail_job(job, exc)
            return False
        return True

    def _report_error(self, exc: BaseException) -> None:
        if self._on_error is not None:
            try:
                self._on_error(exc)
            except Exception:
                LOGGER.error(
                    "MotionScheduler on_error 回调自身抛异常",
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
        else:
            LOGGER.error(
                "MotionScheduler 任务失败: %s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    def _advance_spring(self, job: _Job, dt: float) -> None:
        spring = job.spring
        assert spring is not None
        if job.immediate:
            spring.snap()
        else:
            spring.step(dt)
        if not self._invoke(job, job.on_frame, spring.value):  # type: ignore[arg-type]
            return
        if job.id not in self._jobs:
            return
        if job.immediate or spring.settled:
            self._complete_job(job)

    def _advance_effect(self, job: _Job, dt: float) -> None:
        if job.immediate:
            progress = 1.0
        else:
            job.elapsed += dt
            # 吸收浮点累加误差：160ms 在 100fps 下恰好 16 帧收尾
            if job.duration <= 0.0 or job.elapsed >= job.duration - 1e-9:
                progress = 1.0
            else:
                progress = job.elapsed / job.duration
        if progress >= 1.0:
            eased = 1.0
        else:
            easing = job.easing
            assert easing is not None
            eased = float(easing(progress))
        if not self._invoke(job, job.on_frame, eased):  # type: ignore[arg-type]
            return
        if job.id not in self._jobs:
            return
        if progress >= 1.0:
            self._complete_job(job)

    def _tick(self) -> None:
        """ticker 唯一入口：所有任务共享一次 after。"""
        self._ticker_id = None
        now = self._clock()
        if self._last_time is None:
            dt = self._interval
        else:
            dt = now - self._last_time
        self._last_time = now
        if not isinstance(dt, (int, float)) or not math.isfinite(dt) or dt < 0.0:
            dt = 0.0
        if dt > self.max_dt:
            dt = self.max_dt

        for job in list(self._jobs.values()):
            if job.id not in self._jobs:
                continue
            try:
                if job.kind == "spring":
                    self._advance_spring(job, dt)
                else:
                    self._advance_effect(job, dt)
            except Exception as exc:
                if job.id in self._jobs:
                    self._fail_job(job, exc)
                else:
                    self._report_error(exc)

        # 任务内部可能新注册/取消任务；统一在这里决定是否续帧
        self._ensure_ticker()


# ---------------------------------------------------------------------------
# 系统偏好
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MotionPreferences:
    """用户动效偏好快照。"""

    reduced_motion: bool = False
    high_contrast: bool = False


def _parse_bool(value: Optional[str]) -> Optional[bool]:
    if value is None:
        return None
    token = str(value).strip().lower()
    if token in ("1", "true", "yes", "on"):
        return True
    if token in ("0", "false", "no", "off"):
        return False
    return None


def _read_registry_value(subkey: str, name: str) -> Any:
    """读取 HKCU 注册表值；任何失败返回 None。仅 Windows 有意义。"""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            value, _ = winreg.QueryValueEx(key, name)
        return value
    except Exception:
        return None


def _win_client_area_animation_enabled() -> bool:
    """Windows「动画效果」(SPI_GETCLIENTAREAANIMATION)，失败回退 MinAnimate。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enabled = wintypes.BOOL(1)
        # SPI_GETCLIENTAREAANIMATION = 0x1042
        ok = user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
        if ok:
            return bool(enabled.value)
    except Exception:
        pass
    raw = _read_registry_value(
        r"Control Panel\Desktop\WindowMetrics", "MinAnimate"
    )
    if raw is None:
        return True
    try:
        return int(str(raw).strip()) != 0
    except (TypeError, ValueError):
        return True


def _win_high_contrast_enabled() -> bool:
    """Windows 高对比度模式 (SPI_GETHIGHCONTRAST)，失败回退 Flags 注册表值。"""
    try:
        import ctypes
        from ctypes import wintypes

        class HIGHCONTRASTW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("lpszDefaultScheme", wintypes.LPWSTR),
            ]

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hc = HIGHCONTRASTW()
        hc.cbSize = ctypes.sizeof(HIGHCONTRASTW)
        # SPI_GETHIGHCONTRAST = 0x0042, HCF_HIGHCONTRASTON = 0x00000001
        ok = user32.SystemParametersInfoW(
            0x0042, hc.cbSize, ctypes.byref(hc), 0
        )
        if ok:
            return bool(hc.dwFlags & 0x00000001)
    except Exception:
        pass
    raw = _read_registry_value(
        r"Control Panel\Accessibility\HighContrast", "Flags"
    )
    if raw is None:
        return False
    try:
        return bool(int(str(raw).strip()) & 0x00000001)
    except (TypeError, ValueError):
        return False


def _detect_windows_preferences() -> tuple[bool, bool]:
    """返回 (reduced_motion, high_contrast)；仅读取 Windows 系统设置。"""
    animation_enabled = _win_client_area_animation_enabled()
    high_contrast = _win_high_contrast_enabled()
    return (not animation_enabled, high_contrast)


def detect_preferences() -> MotionPreferences:
    """探测当前系统的减弱动态效果 / 高对比度偏好。

    * Windows：读取「动画效果」与高对比度设置（失败安全降级为关闭）。
    * 其他平台：默认均为 False。
    * 环境变量 ``PURIFY_REDUCED_MOTION=1``（或 true/yes/on）强制减弱动态效果；
      ``=0``（或 false/no/off）强制关闭；未设置或非法值则采用系统设置。
    """
    reduced_motion = False
    high_contrast = False
    if sys.platform == "win32":
        try:
            reduced_motion, high_contrast = _detect_windows_preferences()
        except Exception:
            reduced_motion, high_contrast = False, False

    override = _parse_bool(os.environ.get(ENV_REDUCED_MOTION))
    if override is not None:
        reduced_motion = override
    return MotionPreferences(
        reduced_motion=bool(reduced_motion),
        high_contrast=bool(high_contrast),
    )
