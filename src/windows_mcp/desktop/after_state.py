"""动作做完后的简短现状：前台窗口、焦点控件、新出现/关掉的窗口。

大模型每调一次工具都要完整地想一轮（几秒），点完、按完快捷键后再专门 Snapshot 一次确认结果，
等于多花一轮。这里让 Click / Type / Shortcut / App 和 Batch 的返回值自带一行“做完后怎样了”，
模型据此直接决定下一步。只用 Win32 枚举窗口 + 一次 UIA GetFocusedElement，几毫秒到几十毫秒。

- capture() 在动作前记下前台窗口和可见顶层窗口；describe() 在动作后对比，最多等 settle 秒
  让对话框、菜单弹出来（前台或窗口集合一变就提前返回）。
- Batch 执行每一步时用 quiet() 关掉逐步汇报，整批做完只报一次。
- describe() 里的 UIA 调用必须在专用 UIA 线程上执行（调用它的工具都是 run_sync_in_thread=False）。
"""

from __future__ import annotations

import contextlib
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

import win32con
import win32gui
import win32process

from windows_mcp.desktop.window_filter import is_cloaked, is_windows_mcp_window

# Batch 执行期间为 True：单个工具不再各自汇报，由 Batch 最后统一汇报
_quiet: ContextVar[bool] = ContextVar("windows_mcp_after_state_quiet", default=False)

# 没有标题也要报的窗口类：弹出菜单、标准对话框
_MENU_CLASS = "#32768"
_DIALOG_CLASS = "#32770"
# 最多列出几个新出现/关掉的窗口
_MAX_LISTED = 3
_POLL = 0.05


@dataclass
class Before:
    """动作前的现场。"""

    foreground: int = 0
    windows: dict[int, str] | None = field(default_factory=dict)  # 句柄 -> 显示名；None = 枚举失败


def _clip(text: str, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _root(hwnd: int) -> int:
    try:
        return win32gui.GetAncestor(hwnd, win32con.GA_ROOT) or hwnd
    except Exception:
        return hwnd


def _foreground() -> int:
    try:
        return _root(win32gui.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _process_name(hwnd: int) -> str:
    try:
        import psutil

        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return psutil.Process(pid).name()
    except Exception:
        return ""


def _display_name(hwnd: int) -> str | None:
    """值得汇报的顶层窗口返回显示名，否则 None（看不见的、自己的提示窗、无标题的普通弹层）。"""
    try:
        if not win32gui.IsWindowVisible(hwnd) or is_windows_mcp_window(hwnd) or is_cloaked(hwnd):
            return None
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if (right <= left or bottom <= top) and not win32gui.IsIconic(hwnd):
            return None
        title = win32gui.GetWindowText(hwnd).strip()
        if title:
            return _clip(title, 50)
        cls = win32gui.GetClassName(hwnd)
        if cls == _MENU_CLASS:
            return "(popup menu)"
        if cls == _DIALOG_CLASS:
            return "(untitled dialog)"
    except Exception:
        return None
    return None


def _top_windows() -> dict[int, str] | None:
    """可见顶层窗口 {句柄: 显示名}；枚举失败返回 None（不能把“没枚举到”当成“窗口关了”）。"""
    found: dict[int, str] = {}

    def visit(hwnd, _):
        name = _display_name(hwnd)
        if name is not None:
            found[hwnd] = name
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:
        return None
    return found


def capture() -> Before:
    """动作前调用：记下前台窗口和可见顶层窗口（纯 Win32，任何线程都可以调）。"""
    return Before(foreground=_foreground(), windows=_top_windows())


def is_quiet() -> bool:
    return _quiet.get()


@contextlib.contextmanager
def quiet():
    """Batch 用：块内的工具不各自汇报现状。"""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


def _focus_text() -> str:
    """当前焦点控件的类型和名字（UIA，须在 UIA 线程上）；取不到时返回空串。"""
    try:
        from windows_mcp.desktop.element_locator import type_name
        from windows_mcp.uia.core import _AutomationClient

        element = _AutomationClient.instance().IUIAutomation.GetFocusedElement()
        if not element:
            return ""
        kind = type_name(element.CurrentControlType)
        name = _clip(element.CurrentName or "", 40)
        return f'{kind} "{name}"' if name else kind
    except Exception:
        return ""


def _listed(verb: str, names: list[str]) -> str:
    text = verb + " " + ", ".join(f'"{n}"' for n in names[:_MAX_LISTED])
    if len(names) > _MAX_LISTED:
        text += f" +{len(names) - _MAX_LISTED} more"
    return text


def describe(before: Before, settle: float = 0.3) -> str:
    """动作后调用：返回一行 "Now: ..."，说明前台窗口、焦点和窗口变化。

    settle 秒内前台窗口或可见窗口集合一有变化就提前结束（弹出的对话框、菜单通常 100~300 ms 出现）。
    """
    deadline = time.monotonic() + max(0.0, settle)
    while True:
        foreground = _foreground()
        windows = _top_windows()
        comparable = windows is not None and before.windows is not None
        changed = foreground != before.foreground or (
            comparable and windows.keys() != before.windows.keys()
        )
        if changed or time.monotonic() >= deadline:
            break
        time.sleep(_POLL)

    parts = []
    if foreground:
        try:
            title = _clip(win32gui.GetWindowText(foreground), 50) or win32gui.GetClassName(foreground)
        except Exception:
            title = ""
        process = _process_name(foreground)
        label = f'foreground "{title}"' + (f" ({process})" if process else "")
        if foreground != before.foreground:
            label += " [changed]"
        parts.append(label)
    focus = _focus_text()
    if focus:
        parts.append(f"focus {focus}")
    opened = closed = []
    if comparable:
        opened = [name for hwnd, name in windows.items() if hwnd not in before.windows]
        closed = [name for hwnd, name in before.windows.items() if hwnd not in windows]
    if opened:
        parts.append(_listed("opened", opened))
    if closed:
        parts.append(_listed("closed", closed))
    return "Now: " + "; ".join(parts) + "." if parts else ""


def maybe_capture() -> Before | None:
    """单个工具开头调用：Batch 执行期间不取现场，省掉一次窗口枚举。"""
    if is_quiet():
        return None
    try:
        return capture()
    except Exception:
        return None


def with_after(message: str, before: Before | None, settle: float = 0.3) -> str:
    """把现状接在工具的原返回值后面；没取现场（Batch 执行期间）时原样返回。"""
    if before is None or is_quiet():
        return message
    try:
        after = describe(before, settle)
    except Exception:
        return message
    return f"{message}\n{after}" if after else message
