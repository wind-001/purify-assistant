"""视觉令牌：颜色、字体与布局尺寸。

业务组件不得自行书写颜色/字体字面量；统一从这里取 ``Palette``。
高对比度模式下只切换调色板，不改变交互结构与动效令牌。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Palette:
    surface: str
    surface_muted: str
    track: str
    hover: str
    selected: str
    border: str
    text: str
    text_dim: str
    accent: str
    accent_soft: str
    accent_pressed: str
    on_accent: str
    danger: str
    danger_pressed: str
    success: str
    warning: str
    transparent: str
    toast_bg: str
    toast_fg: str
    ball_fallback: str
    ball_outline: str
    ball_title: str
    ball_text: str
    ball_dim: str
    pill_bg: str
    pill_outline: str
    pill_text: str
    focus_ring: str


_STANDARD = Palette(
    # 宣纸暖底 + 墨色文字 + 朱砂印章 + 青铜描边
    surface="#F7EFE2",
    surface_muted="#EFE2CF",
    track="#DECBB1",
    hover="#F1E4D2",
    selected="#EAD7BE",
    border="#C9B28A",
    text="#3A2B23",
    text_dim="#6F5B4A",
    accent="#9A3B2A",
    accent_soft="#F0DAC8",
    accent_pressed="#742A1E",
    on_accent="#FFF8EE",
    danger="#9E2B25",
    danger_pressed="#721A17",
    success="#3F6B4F",
    warning="#8A5A1F",
    transparent="#010203",
    toast_bg="#2E211B",
    toast_fg="#FFF6E8",
    ball_fallback="#2E211B",
    ball_outline="#C9B28A",
    ball_title="#4A3328",
    ball_text="#2E211B",
    ball_dim="#5A4638",
    pill_bg="#9A3B2A",
    pill_outline="#742A1E",
    pill_text="#FFF8EE",
    focus_ring="#6B4A32",
)

# Windows 高对比度：更粗的描边对比、纯黑/纯白文字、避免低对比橙色小字。
_HIGH_CONTRAST = Palette(
    surface="#FFFFFF",
    surface_muted="#F0F0F0",
    track="#767676",
    hover="#E8EEF7",
    selected="#D6E4FF",
    border="#000000",
    text="#000000",
    text_dim="#3A3A3A",
    accent="#0047B3",
    accent_soft="#D6E4FF",
    accent_pressed="#00347F",
    on_accent="#FFFFFF",
    danger="#B00000",
    danger_pressed="#7A0000",
    success="#006300",
    warning="#7A3D00",
    transparent="#010203",
    toast_bg="#000000",
    toast_fg="#FFFFFF",
    ball_fallback="#000000",
    ball_outline="#FFFFFF",
    ball_title="#000000",
    ball_text="#000000",
    ball_dim="#1F1F1F",
    pill_bg="#7A3D00",
    pill_outline="#000000",
    pill_text="#FFFFFF",
    focus_ring="#000000",
)

STANDARD = _STANDARD
HIGH_CONTRAST = _HIGH_CONTRAST


def get_palette(high_contrast: bool = False) -> Palette:
    return HIGH_CONTRAST if high_contrast else STANDARD


# ---- 字体（Windows 自带字体，避免额外下载）----
FONT_UI = "Microsoft YaHei UI"
FONT_NUM = "Consolas"  # 固定字符宽度：百分比/内存数值变化不会左右跳动

# 古风字体候选（按优先级探测本机可用字体；找不到时退回系统 UI 字体）
FONT_CALLIGRAPHY_CANDIDATES = ("华文楷体", "楷体", "STKaiti", "KaiTi", "Noto Serif SC", "Microsoft YaHei UI")
FONT_SERIF_CANDIDATES = ("Noto Serif SC", "华文中宋", "宋体", "SimSun", "Microsoft YaHei UI")
FONT_SANS_CANDIDATES = ("Microsoft YaHei UI", "微软雅黑", "Noto Serif SC")

# ---- 字号令牌（逻辑像素；Tk 传负值即按像素计，由 UI 统一乘 DPI 倍率）----
TYPE_PANEL_TITLE = 22
TYPE_BODY = 13
TYPE_CAPTION = 11
TYPE_BUTTON = 14
TYPE_SEAL = 16
TYPE_BALL_TITLE = 12
TYPE_BALL_PCT = 30
TYPE_BALL_MEM = 11
TYPE_TOAST = 13
TYPE_TOOLTIP = 12

# ---- 布局令牌（px；逻辑尺寸，由缩放因子换算）----
PANEL_W = 480
PANEL_H = 584
PANEL_CORNER_R = 20
PANEL_PAD = 20
PANEL_GAP = 10
ROW_RADIUS = 10
BALL_BASE_SIZE = 120
BALL_MIN_SIZE = 84
BALL_MAX_SIZE = 220
BALL_SCREEN_MARGIN = 16
TOAST_RADIUS = 12
MIN_PANEL_HEIGHT = 420

# 氛围落雪/落花：以 Antigravity 式轻柔雪花为主，点缀少量梅瓣；高对比度不绘制。
SNOW_COUNT = 9
PETAL_COUNT = 2
AMBIENT_COUNT = SNOW_COUNT + PETAL_COUNT
SNOW_COLORS = ("#FFFDF8", "#FBF3E5", "#F4E9D8")
SNOW_SHADOW = "#D5C1A3"
PETAL_COLORS = ("#D8A69C", "#E3B7AD", "#C9938A")

# 悬浮球尺寸档位：滚轮/菜单只在这些离散档位间切换，避免每帧改变窗口尺寸。
SCALE_PRESETS = (0.75, 1.0, 1.25, 1.5)


def scaled_size(base: int, scale: float, *, minimum: int = 0, maximum: int = 9999) -> int:
    """把逻辑尺寸换算为物理像素并四舍五入、夹在允许范围内。"""
    return max(minimum, min(maximum, int(round(base * scale))))
