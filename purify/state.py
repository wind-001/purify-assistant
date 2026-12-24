"""悬浮球交互状态机（显式、可观测）。

状态由主应用在事件发生时同步写入；视觉弹簧/窗口动画仍由各原语独立驱动，
因此状态切换不会被动画阻塞。``set()`` 是软校验：记录合法迁移，但不会因
某个特殊时序让界面崩溃。
"""

from __future__ import annotations

from enum import Enum
from typing import Callable


class OrbState(str, Enum):
    IDLE = "idle"
    HOVER = "hover"
    PRESSED = "pressed"
    DRAGGING = "dragging"
    SNAPPING = "snapping"
    EXPANDING = "expanding"
    EXPANDED = "expanded"
    ACCELERATING = "accelerating"
    ERROR = "error"


# 文档与测试使用；应用侧的 set() 为软校验（未知迁移仍会记录）。
VALID_TRANSITIONS: dict[OrbState, frozenset[OrbState]] = {
    OrbState.IDLE: frozenset({
        OrbState.HOVER, OrbState.PRESSED, OrbState.EXPANDING,
        OrbState.ACCELERATING, OrbState.ERROR,
    }),
    OrbState.HOVER: frozenset({
        OrbState.IDLE, OrbState.PRESSED, OrbState.EXPANDING,
        OrbState.ACCELERATING, OrbState.ERROR,
    }),
    OrbState.PRESSED: frozenset({
        OrbState.IDLE, OrbState.HOVER, OrbState.DRAGGING,
        OrbState.SNAPPING, OrbState.EXPANDING, OrbState.ERROR,
    }),
    OrbState.DRAGGING: frozenset({
        OrbState.SNAPPING, OrbState.IDLE, OrbState.HOVER, OrbState.ERROR,
    }),
    OrbState.SNAPPING: frozenset({
        OrbState.IDLE, OrbState.HOVER, OrbState.PRESSED,
        OrbState.DRAGGING, OrbState.ERROR,
    }),
    OrbState.EXPANDING: frozenset({
        OrbState.EXPANDED, OrbState.IDLE, OrbState.HOVER,
        OrbState.PRESSED, OrbState.ERROR,
    }),
    OrbState.EXPANDED: frozenset({
        OrbState.IDLE, OrbState.HOVER, OrbState.PRESSED,
        OrbState.DRAGGING, OrbState.SNAPPING, OrbState.EXPANDING,
        OrbState.ACCELERATING, OrbState.ERROR,
    }),
    OrbState.ACCELERATING: frozenset({
        OrbState.EXPANDED, OrbState.IDLE, OrbState.HOVER, OrbState.ERROR,
    }),
    OrbState.ERROR: frozenset({
        OrbState.IDLE, OrbState.HOVER, OrbState.PRESSED, OrbState.EXPANDING,
    }),
}


class OrbStateMachine:
    """只记录主交互状态；订阅者在状态变化时收到旧/新状态。"""

    def __init__(self, initial: OrbState = OrbState.IDLE) -> None:
        self._state = OrbState(initial)
        self._listeners: list[Callable[[OrbState, OrbState], None]] = []
        self._history: list[OrbState] = [self._state]

    @property
    def state(self) -> OrbState:
        return self._state

    @property
    def history(self) -> tuple[OrbState, ...]:
        return tuple(self._history)

    def subscribe(self, listener: Callable[[OrbState, OrbState], None]) -> None:
        self._listeners.append(listener)

    def can_transition(self, new_state: OrbState) -> bool:
        new_state = OrbState(new_state)
        return new_state == self._state or new_state in VALID_TRANSITIONS[self._state]

    def set(self, new_state: OrbState) -> bool:
        """切换到新状态；相同状态返回 False，实际变化返回 True。"""
        new_state = OrbState(new_state)
        if new_state == self._state:
            return False
        old = self._state
        self._state = new_state
        self._history.append(new_state)
        if len(self._history) > 64:
            del self._history[:-64]
        for listener in tuple(self._listeners):
            try:
                listener(old, new_state)
            except Exception:
                pass
        return True

    def reset(self) -> None:
        self._state = OrbState.IDLE
        self._history = [self._state]
