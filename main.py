"""Purify 入口：单实例检查 → 声明 DPI 感知 → 启动悬浮球。"""

import os
import sys
import tkinter as tk
from tkinter import messagebox

# 正常固定使用同一互斥体；测试/并行冒烟可用环境变量换名，避免误撞用户实例。
MUTEX_NAME = os.environ.get("PURIFY_INSTANCE_MUTEX", "Purify_SingleInstance_Mutex")
_mutex_handle = None  # 抓住互斥体句柄，防止被垃圾回收导致锁失效


def _already_running():
    """用 Windows 命名互斥体判断是否已有实例在跑（内核随进程退出自动释放）。"""
    global _mutex_handle
    try:
        import ctypes

        _mutex_handle = ctypes.windll.kernel32.CreateMutexW(None, True, MUTEX_NAME)
        return ctypes.windll.kernel32.GetLastError() == 183
    except Exception:
        return False  # 判断不了就放行，别把程序锁死在外面


def main():
    if _already_running():
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(
            "Purify", "主人您好,您的进程管理器已经启动了哦! 天天开心!!!")
        sys.exit(0)

    try:
        from purify.window import enable_dpi_awareness
        enable_dpi_awareness()  # 必须在创建任何 Tk 窗口之前
    except Exception:
        pass

    try:
        from purify.app import PurifyApp
    except ModuleNotFoundError as e:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Purify 启动失败",
            f"缺少依赖:{e.name}\n\n请先执行:\npip install -r requirements.txt")
        sys.exit(1)

    app = PurifyApp()
    try:
        app.mainloop()
    except tk.TclError:
        # 关窗口的一瞬间窗口已销毁，收尾回调可能抛这个，无害
        pass


if __name__ == "__main__":
    main()
