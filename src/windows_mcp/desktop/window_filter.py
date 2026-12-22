"""Snapshot 枚举顶层窗口时的廉价预筛：只用 Win32 判断，不做任何 UI Automation 调用。

Snapshot 先枚举所有可见顶层窗口，再对每个窗口做多次 UIA 调用（get_windows 判断是不是应用窗口，
控件树再逐个遍历）。下面几类窗口用户看不见也点不到，读它们只是白花时间：

- windows-mcp 自己的窗口（“AI 控制中”提示框的边框/通知/光标光晕、截图闪光框）。
  它们的线程每 30~50 ms 才抽一次消息；本进程对它们发起的 UIA 调用（ElementFromHandle 发出的
  WM_GETOBJECT、Win32 代理读属性时同进程 GetWindowText 等）都是要窗口线程处理的消息，
  每次往返都要等到下一次抽消息，一个窗口在 get_windows 和控件树里累计约 2 秒。按进程 ID 排除；
  另一个 windows-mcp 实例（另一个客户端启动的）画的提示窗口不在本进程，按类名前缀兜底。
- 被 DWM 隐藏（cloaked）的窗口：挂起的 UWP 应用框架、explorer 的 DummyDWMListenerWindow 等，
  屏幕上不显示，Alt+Tab 也不列出。
- 没有最小化却零尺寸的窗口：画不出任何内容，子窗口也会被裁掉。最小化的应用窗口不在此列，
  它们仍要出现在“已打开窗口”列表里。
"""

import ctypes
import logging
import os
from ctypes import wintypes

import win32gui
import win32process

logger = logging.getLogger(__name__)

# windows-mcp 自己创建的窗口类名前缀：control_overlay 的提示框（WindowsMCPControl_*）、
# control_win32 的隐藏消息窗口（WindowsMCPControl<线程号>）、flash_overlay 的截图闪光框（WindowsMCPFlash_*）
OWN_WINDOW_CLASS_PREFIXES = ("WindowsMCPControl", "WindowsMCPFlash")

_DWMWA_CLOAKED = 14

# 用独立的 WinDLL 实例声明参数类型：ctypes.windll 的函数对象是进程共享的，
# 在那上面改 argtypes 会影响别处的调用（见 control_overlay.py 里 GetCursorPos 的教训）
try:
    _dwmapi = ctypes.WinDLL("dwmapi")
    _dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
except OSError:  # 没有 DWM 的系统：不做 cloaked 判断
    _dwmapi = None


def is_windows_mcp_window(hwnd: int) -> bool:
    """窗口是不是本服务（或另一个 windows-mcp 实例）自己画的提示窗口。查询出错当作不是。"""
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid == os.getpid():
            return True
        return win32gui.GetClassName(hwnd).startswith(OWN_WINDOW_CLASS_PREFIXES)
    except Exception:
        return False


def is_cloaked(hwnd: int) -> bool:
    """窗口是否被 DWM 隐藏。查询失败（比如 DWM 不可用）当作没隐藏。"""
    if _dwmapi is None:
        return False
    cloaked = wintypes.DWORD(0)
    result = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
    )
    return result == 0 and cloaked.value != 0


def has_no_area(hwnd: int) -> bool:
    """没有最小化、窗口矩形却是空的。"""
    if win32gui.IsIconic(hwnd):
        return False
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    return right <= left or bottom <= top


def is_fully_covered(hwnd: int) -> bool:
    """窗口在屏幕上是否被别的窗口完全挡住（3×3 个采样点都命中别的顶层窗口）。

    Snapshot 会完整遍历“不是普通应用窗口”的顶层窗口（对话框、被模态框禁用的主窗口等），
    其中压在后面、根本看不见的那些白花时间（实测被挡住的 Notepad++ 每次 1 s）。
    查询出错或窗口最小化时返回 False（保持原来的行为：照常遍历）。
    """
    try:
        if win32gui.IsIconic(hwnd):
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right <= left or bottom <= top:
            return False
        for fx in (0.15, 0.5, 0.85):
            for fy in (0.15, 0.5, 0.85):
                point = (int(left + (right - left) * fx), int(top + (bottom - top) * fy))
                hit = win32gui.WindowFromPoint(point)
                if hit and win32gui.GetAncestor(hit, 2) == hwnd:  # 2 = GA_ROOT
                    return False
        return True
    except Exception:
        return False


def should_skip_window(hwnd: int) -> bool:
    """枚举顶层窗口时是否跳过它。任何查询出错都当作不跳过，保持原来的行为。"""
    try:
        return is_windows_mcp_window(hwnd) or is_cloaked(hwnd) or has_no_area(hwnd)
    except Exception:
        logger.debug("Window pre-filter failed for handle %s", hwnd, exc_info=True)
        return False
