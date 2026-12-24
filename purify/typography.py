"""按 DPI 生成统一的像素字号字体对象。

Tk 的负字号表示“像素”，因此我们可以完全掌控跨屏 DPI 行为，
不依赖 Tk 内部的 points→pixels 换算。所有字体只在这里创建。

古风排版：标题/按钮/印章用楷体（华文楷体→楷体→STKaiti），
正文用宋体/Noto Serif SC，路径与辅助说明用雅黑保证小字可读性；
百分比/内存数字仍用 Consolas 等宽字体避免布局跳动。
"""

from __future__ import annotations

from dataclasses import dataclass
import tkinter as tk
import tkinter.font as tkfont

from . import theme


@dataclass
class FontSet:
    panel_title: tkfont.Font
    body: tkfont.Font
    body_bold: tkfont.Font
    num: tkfont.Font
    caption: tkfont.Font
    button: tkfont.Font
    button_bold: tkfont.Font
    seal: tkfont.Font
    ball_title: tkfont.Font
    ball_pct: tkfont.Font
    ball_mem: tkfont.Font
    toast: tkfont.Font
    tooltip: tkfont.Font


@dataclass
class OrbFonts:
    title: tkfont.Font
    pct: tkfont.Font
    mem: tkfont.Font


def _pick_family(root: tk.Misc, candidates: tuple[str, ...]) -> str:
    """按优先级选本机真实可用的字体族；探测失败时退回最后一个候选。"""
    try:
        available = set(tkfont.families(root))
    except Exception:
        available = set()
    for family in candidates:
        if family in available:
            return family
    return candidates[-1]


def _families(root: tk.Misc) -> tuple[str, str, str]:
    calligraphy = _pick_family(root, theme.FONT_CALLIGRAPHY_CANDIDATES)
    serif = _pick_family(root, theme.FONT_SERIF_CANDIDATES)
    sans = _pick_family(root, theme.FONT_SANS_CANDIDATES)
    return calligraphy, serif, sans


def build_orb_fonts(root: tk.Misc, visual_scale: float) -> OrbFonts:
    """球内文字随「DPI × 用户缩放档位」一起缩放，保证小档位不拥挤。"""
    scale = max(0.5, float(visual_scale))
    calligraphy, serif, _sans = _families(root)

    def font(family: str, px: int, weight: str) -> tkfont.Font:
        size = -max(8, int(round(px * scale)))
        return tkfont.Font(root=root, family=family, size=size, weight=weight)

    return OrbFonts(
        title=font(calligraphy, theme.TYPE_BALL_TITLE, "bold"),
        pct=font(theme.FONT_NUM, theme.TYPE_BALL_PCT, "bold"),
        mem=font(serif, theme.TYPE_BALL_MEM, "normal"),
    )


def build_fonts(root: tk.Misc, dpi_scale: float, high_contrast: bool = False) -> FontSet:
    """根据 DPI 倍率生成全套字体；high_contrast 时正文略加粗提高笔画对比。"""
    normal_weight = "bold" if high_contrast else "normal"
    calligraphy, serif, sans = _families(root)

    def font(family: str, px: int, weight: str = "normal") -> tkfont.Font:
        size = -max(8, int(round(px * dpi_scale)))
        return tkfont.Font(root=root, family=family, size=size, weight=weight)

    return FontSet(
        panel_title=font(calligraphy, theme.TYPE_PANEL_TITLE, "bold"),
        body=font(serif, theme.TYPE_BODY, normal_weight),
        body_bold=font(serif, theme.TYPE_BODY, "bold"),
        num=font(theme.FONT_NUM, theme.TYPE_BODY, normal_weight),
        caption=font(sans, theme.TYPE_CAPTION, normal_weight),
        button=font(calligraphy, theme.TYPE_BUTTON, normal_weight),
        button_bold=font(calligraphy, theme.TYPE_BUTTON, "bold"),
        seal=font(calligraphy, theme.TYPE_SEAL, "bold"),
        ball_title=font(calligraphy, theme.TYPE_BALL_TITLE, "bold"),
        ball_pct=font(theme.FONT_NUM, theme.TYPE_BALL_PCT, "bold"),
        ball_mem=font(serif, theme.TYPE_BALL_MEM, normal_weight),
        toast=font(serif, theme.TYPE_TOAST, normal_weight),
        tooltip=font(serif, theme.TYPE_TOOLTIP, normal_weight),
    )
