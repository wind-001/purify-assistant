"""系统托盘图标：悬浮球“最小化到托盘”后的栖身之所（纯 ctypes，零新依赖）。

最小化后球从桌面消失，任务栏通知区留下一个圆脸图标：
左键点图标，悬浮球回到桌面；右键弹原生菜单（打开加速球 / 退出 Purify）。

托盘事件如何流回 Tk：Shell_NotifyIconW 把鼠标事件以 WM_APP+1 发到注册时
登记的窗口；这里用 SetWindowLongPtrW 把该窗口的窗口过程暂时换成自己的，
托盘消息就地分发给 Python 回调，其余消息原样交还 Tk（CallWindowProcW）。
窗口过程回调和图标句柄都必须挂在 self 上——一旦被垃圾回收，下一条消息
就会让进程崩溃（main.py 抓互斥体句柄防 GC 是同一个坑）。

所有 Windows 调用都可能失败（精简系统、权限策略都可能碰上），这里统一
吞掉异常返回 False，上层据此决定“托盘没立起来就别把球藏掉”。

该功能由主工作树的 45872f6 提交引入；重构后迁移到 ``purify.tray`` 并
接入新架构的右键菜单 / 状态机 / 全屏避让逻辑。
"""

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
GWLP_WNDPROC = -4
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
SM_CXSMICON, SM_CYSMICON = 49, 50
IDI_APPLICATION = 32512
MF_STRING, MF_SEPARATOR = 0x0000, 0x0800
TPM_RIGHTBUTTON, TPM_RETURNCMD, TPM_NONOTIFY = 0x0002, 0x0100, 0x0080
TRAY_MSG = WM_APP + 1          # 托盘 → 我们的窗口
ID_OPEN, ID_QUIT = 1, 2        # 托盘右键菜单项

# 窗口过程签名按指针宽度定：LRESULT / WPARAM 在 64 位下是 8 字节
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
    """一个通知区图标。用法：create → show() / hide() … → destroy()。"""

    def __init__(self, tk_window, tooltip, on_restore, on_quit):
        self._tooltip = tooltip
        self._on_restore = on_restore
        self._on_quit = on_quit
        self._added = False
        self._old_proc = None
        self._hicon = None
        self._proc_ref = None  # 回调必须活到 destroy，否则托盘一点就崩

        u32 = ctypes.windll.user32
        self._u32 = u32
        self._shell = ctypes.windll.shell32
        self._shell.Shell_NotifyIconW.argtypes = [wintypes.DWORD,
                                                  ctypes.c_void_p]
        u32.CallWindowProcW.restype = _LRESULT
        u32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                        wintypes.UINT, _WPARAM, _LPARAM]
        self._hwnd = tk_window.winfo_id()
        self._hicon = self._load_icon(u32)

        # 换窗口过程接管托盘消息；Tk 的原过程存下来，其余消息照旧转发
        self._proc_ref = _WNDPROC(self._proc)
        get_proc, set_proc = self._proc_fns(u32)
        get_proc.restype = ctypes.c_void_p
        get_proc.argtypes = [wintypes.HWND, ctypes.c_int]
        self._old_proc = get_proc(self._hwnd, GWLP_WNDPROC)
        set_proc(self._hwnd, GWLP_WNDPROC, self._proc_ref)

    @staticmethod
    def _proc_fns(u32):
        """读写窗口过程的函数对：32 位 user32 没有 *PtrW 导出，退回 *W。"""
        if hasattr(u32, "SetWindowLongPtrW"):
            return u32.GetWindowLongPtrW, u32.SetWindowLongPtrW
        return u32.GetWindowLongW, u32.SetWindowLongW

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
        if self._hicon is None:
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
        """从通知区撤掉图标（托盘没有“隐藏”一说，恢复时重新注册即可）。"""
        if not self._added:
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
        """撤图标、还原 Tk 的窗口过程。quit_app 收尾时调用。"""
        self.hide()
        if self._old_proc is not None:
            try:
                _, set_proc = self._proc_fns(self._u32)
                set_proc(self._hwnd, GWLP_WNDPROC,
                         ctypes.c_void_p(self._old_proc))
            except Exception:
                pass  # 都在退出了，还原不了也无妨
        self._old_proc = None
        self._proc_ref = None  # 图标句柄不 DestroyIcon：进程马上退出，无感

    def _proc(self, hwnd, msg, wp, lp):
        try:
            if msg == TRAY_MSG:
                if lp == WM_LBUTTONUP:
                    self._on_restore()
                elif lp == WM_RBUTTONUP:
                    self._menu()
                return 0  # 回调返回值必须是纯 int，包成 _LRESULT(0) 反而转换失败
        except Exception:
            pass  # 回调出错也不能把 Tk 的消息循环带崩
        return self._call_tk(hwnd, msg, wp, lp)

    def _call_tk(self, hwnd, msg, wp, lp):
        if self._old_proc is None:
            return 0
        return self._u32.CallWindowProcW(self._old_proc, hwnd, msg, wp, lp)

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
