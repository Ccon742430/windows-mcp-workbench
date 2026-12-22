"""Paste text through the clipboard without losing the user's clipboard.

为什么不能“按完 Ctrl+V 等 0.1 秒就把旧剪贴板写回去”：Ctrl+V 只是把按键放进目标程序的
消息队列，目标程序什么时候真正去读剪贴板由它自己决定——界面线程卡顿时要等它缓过来，
Chromium/Electron 一类程序还会把读取放到稍后异步进行。写回早了，粘进去的就是用户的旧内容
（实测：UI 线程每 400ms 卡 300ms 的靶子 5 次错 3 次；粘贴延后 250ms 读取的靶子 5 次全错）。
另外旧实现只备份纯文本，用户剪贴板里的图片、文件列表、富文本格式会被换成空文本。

现在的做法：
1. 先按原始字节备份剪贴板里所有能复制的格式（文本、富文本、图片、文件列表……）；
2. 用“延迟渲染”放上待粘文本：只声明有 CF_UNICODETEXT、先不给数据。谁来读，系统就向
   我们的隐藏窗口要数据（WM_RENDERFORMAT）——这就是“目标程序已经读剪贴板了”的准确信号；
3. 按 Ctrl+V，一边处理消息一边等这个信号；等到后稍等片刻让对方读完，再恢复用户原来的内容；
4. 拿不到准确信号时（先被别的剪贴板工具读走了、或目标根本没去读），退回到“等目标界面线程
   把按键处理完 + 固定余量”。目标界面线程一直不响应就不恢复：宁可让剪贴板留着待粘文本，
   也不让它缓过来以后把用户的旧内容（可能是密码）粘进去。

整个过程只在调用线程里进行（隐藏窗口属于调用线程，等待期间由本线程处理消息）。
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

import pywintypes
import win32api
import win32clipboard
import win32con
import win32event
import win32gui
import win32process

logger = logging.getLogger(__name__)

# 目标程序读走剪贴板后再等多久才恢复：给它把剪贴板关掉、偶尔还要再读一种格式留点时间
AFTER_READ_GRACE_SECONDS = 0.1
# 按下 Ctrl+V 后最多等目标程序来读多久（卡顿的程序要等它缓过来）
READ_TIMEOUT_SECONDS = 2.0
# 退路：等目标界面线程处理完排队按键的上限，以及之后给异步读取留的余量
IDLE_TIMEOUT_SECONDS = 2.0
FALLBACK_SETTLE_SECONDS = 0.3
# 备份上限：剪贴板里内容太大（比如从 Excel 复制了一大片）就不走剪贴板，改用逐字输入
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024

# 这些格式是 GDI 句柄而不是内存块，不能按字节复制；常见的位图会由系统从 CF_DIB 重新合成
_HANDLE_FORMATS = frozenset(
    {
        win32con.CF_BITMAP,
        win32con.CF_METAFILEPICT,
        win32con.CF_PALETTE,
        win32con.CF_ENHMETAFILE,
        win32con.CF_OWNERDISPLAY,
        win32con.CF_DSPBITMAP,
        win32con.CF_DSPMETAFILEPICT,
        win32con.CF_DSPENHMETAFILE,
    }
)

# 让 Win+V 剪贴板历史、云剪贴板和守规矩的剪贴板工具跳过这段临时文本：
# 既不留下 AI 代打的内容，也不会被它们抢先读走、吞掉“目标已读取”的信号
_PRIVACY_FORMATS = (
    ("ExcludeClipboardContentFromMonitorProcessing", b"\x00\x00\x00\x00"),
    ("CanIncludeInClipboardHistory", b"\x00\x00\x00\x00"),
    ("CanUploadToCloudClipboard", b"\x00\x00\x00\x00"),
)

_WINDOW_CLASS = "WindowsMCPPasteSource"

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE
_user32.GetClipboardOwner.restype = wintypes.HWND
_user32.GetOpenClipboardWindow.restype = wintypes.HWND
_user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_size_t),
]
_user32.SendMessageTimeoutW.restype = ctypes.c_size_t
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL
_kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.restype = ctypes.c_size_t
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

_GMEM_MOVEABLE = 0x0002

_SMTO_ABORTIFHUNG = 0x0002

_paste_lock = threading.Lock()
_class_lock = threading.Lock()
_class_registered = False
_sources: dict[int, "_DelayedText"] = {}


# ---------------------------------------------------------------- 剪贴板备份/恢复
def _pump_messages() -> None:
    """处理本线程排队的消息。等剪贴板时也要处理：对方可能正等着我们渲染数据。"""
    win32gui.PumpWaitingMessages()


def _open_clipboard(hwnd: int | None, timeout: float = 1.0) -> bool:
    """别的程序正开着剪贴板时 OpenClipboard 会失败，边处理消息边重试"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            win32clipboard.OpenClipboard(hwnd)
            return True
        except pywintypes.error:
            if time.monotonic() >= deadline:
                return False
            _pump_messages()
            time.sleep(0.01)


def _read_global(fmt: int) -> bytes | None:
    """剪贴板已打开时，按原始字节读出一个内存块格式（文件列表 CF_HDROP 也能原样搬）"""
    try:
        handle = win32clipboard.GetClipboardDataHandle(fmt)
    except pywintypes.error:
        return None
    size = _kernel32.GlobalSize(handle) if handle else 0
    if not size:
        return None
    pointer = _kernel32.GlobalLock(handle)
    if not pointer:
        return None
    try:
        return ctypes.string_at(pointer, size)
    finally:
        _kernel32.GlobalUnlock(handle)


def _write_global(fmt: int, data: bytes) -> bool:
    """剪贴板已打开时，按原始字节写回一个格式（pywin32 写文本格式会自作主张多补一个结尾 0）"""
    handle = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, max(len(data), 1))
    if not handle:
        return False
    pointer = _kernel32.GlobalLock(handle)
    if not pointer:
        _kernel32.GlobalFree(handle)
        return False
    ctypes.memmove(pointer, data, len(data))
    _kernel32.GlobalUnlock(handle)
    if not _user32.SetClipboardData(fmt, handle):
        _kernel32.GlobalFree(handle)   # 没交出去的内存要自己释放
        return False
    return True


def snapshot_clipboard() -> list[tuple[int, bytes]] | None:
    """备份剪贴板的全部内存块格式，保持原来的格式顺序（程序按顺序挑首选格式）。

    剪贴板一直打不开、或内容超过 MAX_SNAPSHOT_BYTES 时返回 None：这时不该动剪贴板。
    剪贴板本来是空的就返回空列表（恢复时照样清空）。
    """
    if not _open_clipboard(None):
        return None
    try:
        items: list[tuple[int, bytes]] = []
        total = 0
        fmt = win32clipboard.EnumClipboardFormats(0)
        while fmt:
            if fmt not in _HANDLE_FORMATS:
                data = _read_global(fmt)
                if data is not None:
                    total += len(data)
                    if total > MAX_SNAPSHOT_BYTES:
                        return None
                    items.append((fmt, data))
            fmt = win32clipboard.EnumClipboardFormats(fmt)
        return items
    finally:
        win32clipboard.CloseClipboard()


def _window_pid(hwnd: int | None) -> int:
    if not hwnd:
        return 0
    try:
        return win32process.GetWindowThreadProcessId(hwnd)[1]
    except pywintypes.error:
        return 0


def _wait_until_responsive(hwnd: int, timeout: float) -> bool:
    """等窗口所在线程处理完手头的消息（发一个 WM_NULL 看它多久回）。

    等待期间本线程照样处理别人发来的消息，所以目标这时来要剪贴板数据也不会卡死。
    """
    if not hwnd or not win32gui.IsWindow(hwnd):
        return True
    result = ctypes.c_size_t()
    answered = _user32.SendMessageTimeoutW(
        hwnd, win32con.WM_NULL, 0, 0, _SMTO_ABORTIFHUNG, int(timeout * 1000), ctypes.byref(result)
    )
    return bool(answered)


# ---------------------------------------------------------------- 延迟渲染的待粘文本
def _wndproc(hwnd, msg, wparam, lparam):
    source = _sources.get(hwnd)
    if source is not None and msg == win32con.WM_RENDERFORMAT:
        source.on_render_request()
        return 0
    if source is not None and msg == win32con.WM_RENDERALLFORMATS:
        source.render_now()
        return 0
    return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)


def _ensure_window_class() -> None:
    global _class_registered
    with _class_lock:
        if _class_registered:
            return
        wc = win32gui.WNDCLASS()
        wc.lpszClassName = _WINDOW_CLASS
        wc.lpfnWndProc = _wndproc
        wc.hInstance = win32api.GetModuleHandle(None)
        try:
            win32gui.RegisterClass(wc)
        except pywintypes.error as exc:
            if exc.winerror != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise
        _class_registered = True


class _DelayedText:
    """一个只收消息的隐藏窗口，作为剪贴板主人，用延迟渲染提供待粘文本。"""

    def __init__(self, text: str) -> None:
        self.data = (text + "\0").encode("utf-16-le")   # CF_UNICODETEXT：UTF-16 加结尾 0
        self.hwnd = 0
        self.reader_pids: list[int] = []   # 每次有人来要数据，记下是哪个进程在读

    def open(self) -> None:
        _ensure_window_class()
        self.hwnd = win32gui.CreateWindowEx(
            0, _WINDOW_CLASS, "windows-mcp paste", 0, 0, 0, 0, 0,
            win32con.HWND_MESSAGE, 0, win32api.GetModuleHandle(None), None,
        )
        _sources[self.hwnd] = self

    def offer(self) -> bool:
        """把待粘文本以延迟渲染方式放上剪贴板；剪贴板一直被占着就返回 False"""
        if not _open_clipboard(self.hwnd):
            return False
        try:
            win32clipboard.EmptyClipboard()
            # 数据句柄传 NULL：等有人来读时系统再发 WM_RENDERFORMAT 向我们要
            _user32.SetClipboardData(win32con.CF_UNICODETEXT, None)
            for name, data in _PRIVACY_FORMATS:
                _write_global(win32clipboard.RegisterClipboardFormat(name), data)
        finally:
            win32clipboard.CloseClipboard()
        return True

    def on_render_request(self) -> None:
        # 读的一方此刻正开着剪贴板，按约定直接 SetClipboardData，不能再 Open/Empty
        self.reader_pids.append(_window_pid(_user32.GetOpenClipboardWindow()))
        _write_global(win32con.CF_UNICODETEXT, self.data)

    def render_now(self) -> None:
        """还欠着数据时把文本真正放上去，之后就不再依赖这个隐藏窗口"""
        if _user32.GetClipboardOwner() != self.hwnd or not _open_clipboard(self.hwnd):
            return
        try:
            if _user32.GetClipboardOwner() == self.hwnd:
                _write_global(win32con.CF_UNICODETEXT, self.data)
        finally:
            win32clipboard.CloseClipboard()

    def pump(self, seconds: float, until: Callable[[], bool] | None = None) -> bool:
        """处理消息 seconds 秒；until 返回 True 时提前结束并返回 True"""
        deadline = time.monotonic() + seconds
        while True:
            _pump_messages()
            if until is not None and until():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            win32event.MsgWaitForMultipleObjects(
                [], False, max(1, int(min(remaining, 0.05) * 1000)), win32event.QS_ALLINPUT
            )

    def restore(self, saved: list[tuple[int, bytes]]) -> None:
        """剪贴板还归我们管时，换回用户原来的内容；别人已经放了新内容就不动"""
        if not _open_clipboard(self.hwnd):
            logger.warning("Clipboard stayed busy; the pasted text was left on it")
            return
        try:
            if _user32.GetClipboardOwner() != self.hwnd:
                return
            win32clipboard.EmptyClipboard()
            for fmt, data in saved:
                if not _write_global(fmt, data):
                    logger.debug("Could not restore clipboard format %s", fmt)
        finally:
            win32clipboard.CloseClipboard()

    def close(self, saved: list[tuple[int, bytes]] | None) -> None:
        """saved 不为 None 就恢复用户内容；否则保证待粘文本已经真正放在剪贴板上"""
        try:
            if _user32.GetClipboardOwner() == self.hwnd:
                if saved is not None:
                    self.restore(saved)
                else:
                    self.render_now()
        finally:
            _sources.pop(self.hwnd, None)
            win32gui.DestroyWindow(self.hwnd)


# ---------------------------------------------------------------- 对外接口
def paste_text(text: str, send_paste: Callable[[], None]) -> bool:
    """把 text 经剪贴板粘到当前前台窗口，并在目标读走之后恢复用户原来的剪贴板。

    send_paste 负责真正按下粘贴键（Ctrl+V）。返回 False 表示这次没有动剪贴板
    （剪贴板被占用或原内容太大不便备份），调用方应改用逐字输入。
    """
    with _paste_lock:
        saved = snapshot_clipboard()
        if saved is None:
            logger.info("Clipboard is busy or too large to back up; typing instead of pasting")
            return False
        target = win32gui.GetForegroundWindow()
        target_pid = _window_pid(target)
        source = _DelayedText(text)
        source.open()
        restore = True
        try:
            if not source.offer():
                return False
            send_paste()
            got_read = source.pump(READ_TIMEOUT_SECONDS, until=lambda: bool(source.reader_pids))
            # 打开剪贴板的窗口不属于前台进程，说明是别的剪贴板工具抢先读了，不能当作目标已读
            if got_read and source.reader_pids[0] in (0, target_pid):
                source.pump(AFTER_READ_GRACE_SECONDS)
            else:
                restore = _wait_after_paste_without_signal(target, source)
        finally:
            source.close(saved if restore else None)
        return True


def _wait_after_paste_without_signal(target: int, source: _DelayedText) -> bool:
    """退路：等目标界面线程把排队的按键处理完，再给异步读取留余量。

    返回是否可以恢复。目标一直不响应（卡死或忙得回不了消息）时返回 False，
    免得它缓过来之后把用户的旧剪贴板内容粘进去。
    """
    responsive = _wait_until_responsive(target, IDLE_TIMEOUT_SECONDS)
    source.pump(FALLBACK_SETTLE_SECONDS)
    if not responsive:
        logger.warning("Paste target did not respond; leaving the pasted text on the clipboard")
    return responsive
