"""Win32 系统适配：DPI 感知 / 屏幕 DPI、显示器工作区、前台全屏检测。

本模块可在非 Windows 平台安全导入：所有系统调用都有异常保护，
非 Windows 下退化为返回 ``False`` / ``[]`` / ``96``。
"""

from __future__ import annotations

import ctypes
import os
import sys
from typing import Any, Iterable, Optional

_IS_WINDOWS = sys.platform == "win32"

__all__ = [
    "enable_dpi_awareness",
    "list_work_areas",
    "list_monitor_bounds",
    "foreground_covers_monitor",
    "dpi_for_window",
    "system_dpi",
]

# 桌面 / 任务栏等外壳窗口：它们天然铺满屏幕，但不算“全屏应用”。
_SHELL_WINDOW_CLASSES = frozenset(
    {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "MultitaskingViewFrame",
    }
)

_LOGPIXELSX = 88

try:  # 非 Windows 的精简运行时里 ctypes.wintypes 可能不完整
    from ctypes import wintypes as _wintypes

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", _wintypes.DWORD),
            ("rcMonitor", _wintypes.RECT),
            ("rcWork", _wintypes.RECT),
            ("dwFlags", _wintypes.DWORD),
        ]

except Exception:  # pragma: no cover - 仅在非 Windows 精简环境触发
    _wintypes = None
    _MONITORINFO = None


def _windll():
    """返回 ctypes.windll；非 Windows 返回 None。"""
    return getattr(ctypes, "windll", None)


def _handle_value(item: Any) -> int:
    """把 HWND / ctypes 句柄 / int / None 归一为非负-ish 整数。"""
    value = getattr(item, "value", item)
    try:
        if not value:
            return 0
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


# ---------------------------------------------------------------------------
# DPI
# ---------------------------------------------------------------------------


def enable_dpi_awareness() -> bool:
    """开启进程 DPI 感知，成功返回 True。

    优先级：PerMonitorV2（Win10 1703+）→ PerMonitor V1（Win8.1+）→
    System DPI Aware（Vista+）。非 Windows 或全部失败返回 False。
    应在创建 Tk 根窗口之前调用。
    """
    if not _IS_WINDOWS:
        return False
    windll = _windll()
    if windll is None:
        return False

    user32 = getattr(windll, "user32", None)
    if user32 is not None:
        try:
            set_context = user32.SetProcessDpiAwarenessContext
            set_context.argtypes = [ctypes.c_void_p]
            set_context.restype = ctypes.c_int
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (HANDLE)-4
            if set_context(ctypes.c_void_p(-4)):
                return True
        except Exception:
            pass

    shcore = getattr(windll, "shcore", None)
    if shcore is not None:
        try:
            set_awareness = shcore.SetProcessDpiAwareness
            set_awareness.argtypes = [ctypes.c_int]
            set_awareness.restype = ctypes.c_long
            # PROCESS_PER_MONITOR_DPI_AWARE == 2；S_OK == 0
            if set_awareness(2) == 0:
                return True
        except Exception:
            pass

    if user32 is not None:
        try:
            set_legacy = user32.SetProcessDPIAware
            set_legacy.argtypes = []
            set_legacy.restype = ctypes.c_int
            if set_legacy():
                return True
        except Exception:
            pass
    return False


def _try_get_dpi_for_window(hwnd: int) -> int:
    """调用 GetDpiForWindow；失败、不存在或结果异常返回 0。"""
    if not _IS_WINDOWS:
        return 0
    try:
        windll = _windll()
        if windll is None:
            return 0
        get_dpi = windll.user32.GetDpiForWindow
        get_dpi.argtypes = [ctypes.c_void_p]
        get_dpi.restype = ctypes.c_uint
        dpi = int(get_dpi(ctypes.c_void_p(int(hwnd))))
        return dpi if 0 < dpi <= 10000 else 0
    except Exception:
        return 0


def _try_get_dpi_for_system() -> int:
    """调用 GetDpiForSystem；失败、不存在或结果异常返回 0。"""
    if not _IS_WINDOWS:
        return 0
    try:
        windll = _windll()
        if windll is None:
            return 0
        get_dpi = windll.user32.GetDpiForSystem
        get_dpi.argtypes = []
        get_dpi.restype = ctypes.c_uint
        dpi = int(get_dpi())
        return dpi if 0 < dpi <= 10000 else 0
    except Exception:
        return 0


def _device_dpi(hwnd: int) -> int:
    """用 GetDC + GetDeviceCaps(LOGPIXELSX) 读取 DPI；失败返回 0。"""
    if not _IS_WINDOWS:
        return 0
    user32 = None
    gdi32 = None
    try:
        windll = _windll()
        if windll is not None:
            user32 = getattr(windll, "user32", None)
            gdi32 = getattr(windll, "gdi32", None)
        if user32 is None or gdi32 is None:
            return 0
        get_dc = user32.GetDC
        get_dc.argtypes = [ctypes.c_void_p]
        get_dc.restype = ctypes.c_void_p
        hdc = get_dc(ctypes.c_void_p(int(hwnd) if hwnd else None))
        if not hdc:
            return 0
        try:
            get_caps = gdi32.GetDeviceCaps
            get_caps.argtypes = [ctypes.c_void_p, ctypes.c_int]
            get_caps.restype = ctypes.c_int
            dpi = int(get_caps(ctypes.c_void_p(hdc), _LOGPIXELSX))
            return dpi if 0 < dpi <= 10000 else 0
        finally:
            try:
                release_dc = user32.ReleaseDC
                release_dc.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                release_dc.restype = ctypes.c_int
                release_dc(
                    ctypes.c_void_p(int(hwnd) if hwnd else None),
                    ctypes.c_void_p(hdc),
                )
            except Exception:
                pass
    except Exception:
        return 0


def system_dpi() -> int:
    """返回系统 DPI（96 为 100% 缩放）；非 Windows 或读取失败返回 96。"""
    if not _IS_WINDOWS:
        return 96
    dpi = _try_get_dpi_for_system()
    if dpi > 0:
        return dpi
    dpi = _device_dpi(0)
    if dpi > 0:
        return dpi
    return 96


def dpi_for_window(hwnd: int) -> int:
    """返回窗口 ``hwnd`` 所在显示器的 DPI；无效或失败时逐级回退到 96。

    优先 ``user32.GetDpiForWindow``；失败时用 ``GetDC(hwnd)`` +
    ``GetDeviceCaps(LOGPIXELSX)``；仍失败回退 :func:`system_dpi` / 96。
    非 Windows 返回 96。跨屏拖拽结束后可据返回值刷新界面缩放。
    """
    if not _IS_WINDOWS:
        return 96
    value = _handle_value(hwnd)
    if value > 0:
        dpi = _try_get_dpi_for_window(value)
        if dpi > 0:
            return dpi
    dpi = _device_dpi(value)
    if dpi > 0:
        return dpi
    return system_dpi()


# ---------------------------------------------------------------------------
# 显示器枚举
# ---------------------------------------------------------------------------


def _enumerate_monitors() -> list[
    tuple[tuple[int, int, int, int], tuple[int, int, int, int]]
]:
    """枚举所有显示器，返回 ``[(rcWork, rcMonitor), ...]``（均为 LTRB 整数）。

    失败时抛出异常（由调用方决定降级策略）。
    """
    if not _IS_WINDOWS or _MONITORINFO is None or _wintypes is None:
        return []
    windll = _windll()
    if windll is None:
        return []
    user32 = windll.user32
    collected: list[
        tuple[tuple[int, int, int, int], tuple[int, int, int, int]]
    ] = []

    proto = ctypes.WINFUNCTYPE(
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(_wintypes.RECT),
        ctypes.c_ssize_t,
    )

    get_info = user32.GetMonitorInfoW
    get_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
    get_info.restype = ctypes.c_int

    def _callback(hmonitor, hdc, lprect, lparam):
        try:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if get_info(ctypes.c_void_p(hmonitor), ctypes.byref(info)):
                work = (
                    int(info.rcWork.left),
                    int(info.rcWork.top),
                    int(info.rcWork.right),
                    int(info.rcWork.bottom),
                )
                full = (
                    int(info.rcMonitor.left),
                    int(info.rcMonitor.top),
                    int(info.rcMonitor.right),
                    int(info.rcMonitor.bottom),
                )
                collected.append((work, full))
        except Exception:
            pass
        return 1

    callback = proto(_callback)
    enum_fn = user32.EnumDisplayMonitors
    enum_fn.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        proto,
        ctypes.c_ssize_t,
    ]
    enum_fn.restype = ctypes.c_int
    enum_fn(None, None, callback, 0)
    return collected


def list_work_areas() -> list[tuple[int, int, int, int]]:
    """返回所有显示器的工作区 ``rcWork`` 列表（LTRB 四元组）。

    非 Windows 或枚举失败返回空列表。
    """
    if not _IS_WINDOWS:
        return []
    try:
        return [work for work, _monitor in _enumerate_monitors()]
    except Exception:
        return []


def list_monitor_bounds() -> list[tuple[int, int, int, int]]:
    """返回所有显示器的完整边界 ``rcMonitor`` 列表（LTRB 四元组）。

    非 Windows 或枚举失败返回空列表。
    """
    if not _IS_WINDOWS:
        return []
    try:
        return [monitor for _work, monitor in _enumerate_monitors()]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# 前台全屏检测
# ---------------------------------------------------------------------------


def _get_foreground_window() -> int:
    if not _IS_WINDOWS:
        return 0
    try:
        windll = _windll()
        if windll is None:
            return 0
        fn = windll.user32.GetForegroundWindow
        fn.argtypes = []
        fn.restype = ctypes.c_void_p
        return int(fn() or 0)
    except Exception:
        return 0


def _get_window_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    if not _IS_WINDOWS or _wintypes is None:
        return None
    try:
        windll = _windll()
        if windll is None:
            return None
        fn = windll.user32.GetWindowRect
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(_wintypes.RECT)]
        fn.restype = ctypes.c_int
        rect = _wintypes.RECT()
        if not fn(ctypes.c_void_p(int(hwnd)), ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        return None


def _window_process_id(hwnd: int) -> int:
    if not _IS_WINDOWS:
        return 0
    try:
        windll = _windll()
        if windll is None:
            return 0
        fn = windll.user32.GetWindowThreadProcessId
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        fn.restype = ctypes.c_uint32
        pid = ctypes.c_uint32(0)
        fn(ctypes.c_void_p(int(hwnd)), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _get_window_class(hwnd: int) -> str:
    if not _IS_WINDOWS:
        return ""
    try:
        windll = _windll()
        if windll is None:
            return ""
        fn = windll.user32.GetClassNameW
        fn.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        fn.restype = ctypes.c_int
        buf = ctypes.create_unicode_buffer(256)
        length = fn(ctypes.c_void_p(int(hwnd)), buf, len(buf))
        if length <= 0:
            return ""
        return buf.value
    except Exception:
        return ""


def _rect_covers(
    outer: Iterable[float], inner: Iterable[float]
) -> bool:
    """``outer``（LTRB）是否完整覆盖 ``inner``（LTRB）。"""
    try:
        ol, ot, oright, ob = (int(v) for v in outer)
        il, it, iright, ib = (int(v) for v in inner)
    except (TypeError, ValueError):
        return False
    return ol <= il and ot <= it and oright >= iright and ob >= ib


def foreground_covers_monitor(ignore_hwnds: Iterable[Any] = ()) -> bool:
    """前台窗口是否完整覆盖了某台显示器；异常一律返回 False。

    - ``ignore_hwnds`` 中的窗口句柄（int / ctypes 句柄）会被忽略；
    - 属于当前进程的窗口自动忽略（悬浮球、面板自身不会让球消失）；
    - 桌面 / 任务栏等外壳窗口（Progman、WorkerW、Shell_TrayWnd 等）忽略；
    - 覆盖判定对比显示器完整边界 ``rcMonitor``，只看工作区（被任务栏截掉
      一截的最大化窗口）不算完整覆盖；
    - 非 Windows 返回 False。
    """
    if not _IS_WINDOWS:
        return False
    try:
        hwnd = _handle_value(_get_foreground_window())
        if not hwnd:
            return False
        ignored = set()
        for item in ignore_hwnds or ():
            value = _handle_value(item)
            if value:
                ignored.add(value)
        if hwnd in ignored:
            return False
        if _window_process_id(hwnd) == os.getpid():
            return False
        if _get_window_class(hwnd) in _SHELL_WINDOW_CLASSES:
            return False
        window_rect = _get_window_rect(hwnd)
        if not window_rect:
            return False
        for _work, monitor in _enumerate_monitors():
            if _rect_covers(window_rect, monitor):
                return True
        return False
    except Exception:
        return False
