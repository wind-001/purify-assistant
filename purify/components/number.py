"""平滑数字过渡原语：数值变化时不触发布局抖动，只重写等宽文本。"""

from __future__ import annotations

from typing import Callable

from ..motion import MotionScheduler, SpringValue


class AnimatedNumber:
    """把目标数值通过 snappy spring 过渡到显示文本。

    回调只在格式化结果实际变化时触发，业务方只需更新 ``Label`` /
    ``Canvas text`` 的文本；固定宽度数字使用等宽字体，左邻布局不移动。
    """

    def __init__(
        self,
        initial: float,
        formatter: Callable[[float], str],
        scheduler: MotionScheduler,
        on_change: Callable[[str], None],
        *,
        spec: str = "snappy",
        reduced_motion: bool = False,
    ) -> None:
        self._spring = SpringValue(initial, spec)
        self._formatter = formatter
        self._scheduler = scheduler
        self._on_change = on_change
        self._reduced = reduced_motion
        self._handle = None
        self._text = formatter(initial)

    @property
    def text(self) -> str:
        return self._text

    @property
    def value(self) -> float:
        return self._spring.value

    @property
    def target(self) -> float:
        return self._spring.target

    @property
    def settled(self) -> bool:
        return self._spring.settled

    def set(self, value: float, *, animate: bool = True) -> None:
        """设置新目标；再次调用会从当前位置/速度无缝重定向。"""
        value = float(value)
        if not animate or self._reduced:
            self._cancel()
            self._spring.snap(value)
            self._publish()
            return
        if abs(value - self._spring.target) < 1e-9 and self._spring.settled:
            return
        self._spring.set_target(value)
        self._schedule()

    def snap(self, value: float) -> None:
        self.set(value, animate=False)

    def _cancel(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _schedule(self) -> None:
        self._cancel()
        if self._spring.settled:
            self._publish()
            return
        self._handle = self._scheduler.track(self._spring, lambda _v: self._publish())

    def _publish(self) -> None:
        text = self._formatter(self._spring.value)
        if text != self._text:
            self._text = text
            self._on_change(text)
