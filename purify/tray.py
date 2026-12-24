"""系统托盘图标：悬浮球“最小化到托盘 / 关闭到托盘”后的栖身之所。

实现要点（v1.2.2 修复）
----------------------
早先版本把托盘消息挂到 Tk 主窗口的 ``winfo_id()`` 上，并替换它的窗口过程。
Tk 的 ``withdraw()`` / ``deiconify()`` 会让该窗口的底层生命周期变化，结果
托盘图标过一会儿被系统清掉、点击也收不到回调。

现在托盘图标改挂在一个**独立创建的原生隐藏窗口**上（纯 ctypes）：
* 它不依赖 Tk 主窗口的显示/隐藏，球收进托盘后窗口仍然有效；
* Tk 主循环在 UI 线程上照常泵送消息，所以托盘消息仍能回到 Python；
* 窗口过程回调通过 ``after_idle`` 投递回 Tk，不在 Win32 回调里直接操作 Tk；
* 托盘创建/注册失败返回 False，由上层决定“绝不把球藏掉”。

零新增依赖，Windows 专用。
"""

from __future__ import annotations

import ctypes
import os
import tempfile
from ctypes import wintypes

from . import ballart

# ---- Windows 常量（Shell_NotifyIcon / TrackPopupMenu 文档原值）----
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
WM_APP, WM_NULL = 0x8000, 0
WM_LBUTTONUP, WM_RBUTTONUP = 0x0202, 0x0205
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
SM_CXSMICON, SM_CYSMICON = 49, 50
IDI_APPLICATION = 32512
MF_STRING, MF_SEPARATOR = 0x0000, 0x0800
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x0002, 0x0100, 0x0080
TRAY_MSG = WM_APP + 1          # 托盘 → 我们的隐藏窗口
ID_OPEN, ID_QUIT = 1, 2        # 托盘右键菜单项

if ctypes.sizeof(ctypes.c_void_p) == 8:
    _LRESULT, _WPARAM, _LPARAM = (
        ctypes.c_longlong, ctypes.c_ulonglong, ctypes.c_longlong
    )
else:
    _LRESULT, _WPARAM, _LPARAM = ctypes.c_long, ctypes.c_uint, ctypes.c_long
_WNDPROC = ctypes.WINFUNCTYPE(
    _LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM
)


class _NOTIFYICONDATAW(ctypes.Structure):
    """Shell_NotifyIconW 的参数结构，字段序照 shellapi.h 抄全。"""

    _fields_ = [
        ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD), ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD), ("guidItem", ctypes.c_ubyte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


def _make_icon_file():
    """球脸立绘 → 圆形裁切 → 临时 .ico（Pillow 原生支持 ICO），失败返回 None。"""
    try:
        from PIL import Image, ImageDraw

        src = Image.open(ballart.resource_path("assets/ball_face.png"))
        img = src.convert("RGBA")
        s = min(img.size)
        img = img.crop(
            ((img.width - s) // 2, (img.height - s) // 2,
             (img.width + s) // 2, (img.height + s) // 2)
        )
        mask = Image.new("L", (s * 4, s * 4), 0)  # 4x 超采样圆，边缘才不起锯齿
        ImageDraw.Draw(mask).ellipse((0, 0, s * 4 - 1, s * 4 - 1), fill=255)
        img.putalpha(mask.resize((s, s), Image.LANCZOS))
        path = os.path.join(tempfile.gettempdir(), "purify_tray.ico")
        img.save(path, format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])
        return path
    except Exception:
        return None


class TrayIcon:
    """一个通知区图标。用法：create → show() / hide() … → destroy()。

    图标注册在独立隐藏 Win32 窗口上，不随 Tk 主窗口 withdraw/deiconify 失效。
    ``tk_window`` 参数保留用于 API 兼容，不再用它的 HWND 接收托盘消息。
    """

    def __init__(self, tk_window, tooltip, on_restore, on_quit):
        self._tooltip = tooltip
        self._on_restore = on_restore
        self._on_quit = on_quit
        self._added = False
        self._hwnd = None
        self._class_atom = 0
        self._class_name = None
        self._hinstance = None
        self._proc_ref = None  # 回调必须活到 destroy
        self._hicon = None

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._u32 = u32
        self._shell = ctypes.WinDLL("shell32", use_last_error=True)
        self._shell.Shell_NotifyIconW.argtypes = [wintypes.DWORD,
                                                  ctypes.c_void_p]
        self._shell.Shell_NotifyIconW.restype = wintypes.BOOL

        u32.DefWindowProcW.restype = _LRESULT
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                       _WPARAM, _LPARAM]
        u32.RegisterClassExW.restype = wintypes.ATOM
        u32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u32.UnregisterClassW.restype = wintypes.BOOL
        u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
            wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        u32.DestroyWindow.restype = wintypes.BOOL
        u32.DestroyWindow.argtypes = [wintypes.HWND]

        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self._hinstance = kernel32.GetModuleHandleW(None)

        self._hicon = self._load_icon(u32)
        self._proc_ref = _WNDPROC(self._proc)
        self._create_message_window(u32)

    def _create_message_window(self, u32) -> None:
        """创建独立隐藏顶层窗口，用于长期接收托盘回调消息。"""
        self._class_name = f"PurifyTrayWindow_{id(self):x}"
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._proc_ref
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = self._hinstance
        wc.hIcon = None
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = self._class_name
        wc.hIconSm = None
        atom = u32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            raise OSError(f"RegisterClassExW failed: {ctypes.get_last_error()}")
        self._class_atom = atom
        hwnd = u32.CreateWindowExW(
            0, self._class_name, "Purify Tray", 0,
            0, 0, 0, 0, None, None, self._hinstance, None,
        )
        if not hwnd:
            err = ctypes.get_last_error()
            self._cleanup_class(u32)
            raise OSError(f"CreateWindowExW failed: {err}")
        self._hwnd = hwnd

    def _cleanup_class(self, u32=None) -> None:
        u32 = u32 or self._u32
        if self._class_atom:
            try:
                u32.UnregisterClassW(self._class_name, self._hinstance)
            except Exception:
                pass
            self._class_atom = 0

    def _load_icon(self, u32):
        """球脸 ico 优先，失败退回系统默认图标；再失败返回 None（不藏球）。"""
        try:
            u32.LoadImageW.restype = wintypes.HICON
            u32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                       wintypes.UINT, ctypes.c_int,
                                       ctypes.c_int, wintypes.UINT]
            ico_file = _make_icon_file()
            if ico_file:
                hicon = u32.LoadImageW(
                    None, ico_file, IMAGE_ICON,
                    u32.GetSystemMetrics(SM_CXSMICON),
                    u32.GetSystemMetrics(SM_CYSMICON), LR_LOADFROMFILE)
                if hicon:
                    return hicon
            u32.LoadIconW.restype = wintypes.HICON
            return u32.LoadIconW(None, IDI_APPLICATION)
        except Exception:
            return None

    def show(self):
        """在通知区注册图标。已注册或注册成功返回 True。"""
        if self._added:
            return True
        if self._hicon is None or not self._hwnd:
            return False
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = TRAY_MSG
        nid.hIcon = self._hicon
        nid.szTip = self._tooltip
        try:
            self._added = bool(self._shell.Shell_NotifyIconW(NIM_ADD,
                                                             ctypes.byref(nid)))
        except Exception:
            self._added = False
        return self._added

    def hide(self):
        """从通知区撤掉图标（恢复时重新注册即可）。"""
        if not self._added or not self._hwnd:
            return
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        try:
            self._shell.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception:
            pass
        self._added = False

    def destroy(self):
        """撤图标、销毁独立隐藏窗口并注销类。quit_app 收尾时调用。"""
        self.hide()
        hwnd, self._hwnd = self._hwnd, None
        if hwnd:
            try:
                self._u32.DestroyWindow(hwnd)
            except Exception:
                pass
        self._cleanup_class()
        self._proc_ref = None

    def _proc(self, hwnd, msg, wp, lp):
        try:
            if msg == TRAY_MSG:
                event = int(lp) & 0xFFFF
                if event == WM_LBUTTONUP:
                    self._on_restore()
                elif event == WM_RBUTTONUP:
                    self._menu()
                return 0
            return self._u32.DefWindowProcW(hwnd, msg, wp, lp)
        except Exception:
            return 0

    def _menu(self):
        u32 = self._u32
        hmenu = u32.CreatePopupMenu()
        if not hmenu:
            return
        u32.AppendMenuW.argtypes = [ctypes.c_void_p, wintypes.UINT,
                                    ctypes.c_size_t, wintypes.LPCWSTR]
        u32.AppendMenuW(hmenu, MF_STRING, ID_OPEN, "打开加速球")
        u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        u32.AppendMenuW(hmenu, MF_STRING, ID_QUIT, "退出 Purify")
        # KB135788：弹菜单前必须 SetForegroundWindow，否则点别处菜单收不回去
        u32.SetForegroundWindow(self._hwnd)
        pt = wintypes.POINT()
        u32.GetCursorPos.argtypes = [wintypes.POINTER(wintypes.POINT)]
        u32.GetCursorPos(ctypes.byref(pt))
        u32.TrackPopupMenu.restype = ctypes.c_int
        u32.TrackPopupMenu.argtypes = [ctypes.c_void_p, wintypes.UINT,
                                       ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, wintypes.HWND,
                                       ctypes.c_void_p]
        cmd = u32.TrackPopupMenu(
            hmenu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY,
            pt.x, pt.y, 0, self._hwnd, None
        )
        u32.PostMessageW(self._hwnd, WM_NULL, 0, 0)
        u32.DestroyMenu(hmenu)
        if cmd == ID_OPEN:
            self._on_restore()
        elif cmd == ID_QUIT:
            self._on_quit()
