"""Canvas 绘制辅助：圆角多边形，供面板、球体与浮层复用。"""

from __future__ import annotations

import tkinter as tk
from typing import Any


def round_rect_points(x1: float, y1: float, x2: float, y2: float, r: float) -> list[float]:
    """生成 Tk smooth polygon 使用的 12 点圆角矩形锚点。"""
    r = max(0.0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    return [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]


def draw_round_rect(cv: tk.Canvas, x1: float, y1: float, x2: float, y2: float,
                    r: float, **kwargs: Any) -> int:
    return cv.create_polygon(round_rect_points(x1, y1, x2, y2, r), smooth=True, **kwargs)
