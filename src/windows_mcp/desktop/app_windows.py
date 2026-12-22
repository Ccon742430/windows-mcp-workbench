"""已打开的应用窗口：列出窗口和浏览器标签页、按名字找窗口或标签页、判断某个程序是否已在运行。

用户要 AI 用的软件通常已经开着（浏览器里也已登录好），但模型只看得到前台窗口，
常常另开一个新窗口、再说“找不到”。这里让它先知道任务栏里有什么：
- list_app_windows()：和 Alt+Tab 一样的规则列出应用窗口（可见、未被 DWM 隐藏、有标题、
  不是工具窗口、无所有者或带 WS_EX_APPWINDOW），按 Z 序从前到后；只用 Win32，约 10 ms。
- browser_tabs()：浏览器窗口里的标签页（UIA 找 TabItem，每个窗口约 0.1 s，须在 UIA 线程上）。
- find_target()：App(mode="switch") 用，按“标题相等 → 标题包含 → 程序名 → 标签页名 → 模糊匹配”
  的顺序找，同一级里取最靠前（最近用过）的窗口。
- running_windows()：App(mode="launch") 启动前用，判断开始菜单里的这个程序是否已经有窗口开着
  （按 AppUserModelID、exe 文件名、标题后缀匹配）。
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable

import win32con
import win32gui
import win32process

from windows_mcp.desktop.views import Status
from windows_mcp.desktop.window_filter import is_cloaked, is_windows_mcp_window

logger = logging.getLogger(__name__)

BROWSER_PROCESSES = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "brave.exe",
        "vivaldi.exe",
        "opera.exe",
        "360se.exe",
        "360chromex.exe",
        "qqbrowser.exe",
        "sogouexplorer.exe",
    }
)
# 通用宿主进程：同一个 exe 跑着许多不同的程序（pythonw 跑的 GUI、java 程序、脚本宿主……），
# 只凭进程是它不能断定“开始菜单里的某个程序已经开着”
GENERIC_HOSTS = frozenset(
    {
        "python.exe",
        "pythonw.exe",
        "java.exe",
        "javaw.exe",
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "dllhost.exe",
        "explorer.exe",
        "applicationframehost.exe",
        "electron.exe",
        "node.exe",
    }
)
# 标签页太多时只列这么多个
MAX_TABS_LISTED = 15
# 模糊匹配的门槛：比上游的 70 高，宁可报“没找到”也不切到不相干的窗口
FUZZY_CUTOFF = 80

# Edge 标题里的 “Microsoft​ Edge” 夹着零宽空格；比较前去掉
_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿"))
# Chromium 标签页名称后面附带的悬停信息（内存占用等）
_TAB_SUFFIX = re.compile(r"\s+-\s+(内存使用率|Memory usage|内存使用情况)\s+-\s+.*$")

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def normalize(text: str | None) -> str:
    """比较用：去零宽字符、压空白、忽略大小写。"""
    return " ".join(str(text or "").translate(_ZERO_WIDTH).split()).casefold()


def clean_title(text: str | None) -> str:
    """显示用：去零宽字符、压空白。"""
    return " ".join(str(text or "").translate(_ZERO_WIDTH).split())


@dataclass
class Tab:
    name: str
    selected: bool
    element: Any = field(default=None, repr=False, compare=False)


@dataclass
class AppWindow:
    """一个应用窗口。字段 name/handle/status 与 desktop.views.Window 同名，switch/resize 可直接使用。"""

    handle: int
    name: str
    process: str
    pid: int
    status: Status
    window_aumid: str = ""
    process_aumid: str = ""
    foreground: bool = False
    tab: Tab | None = None  # find_target 命中的是某个标签页时
    exe_path: str = ""  # 进程映像完整路径；读不到（如管理员进程）时为空

    @property
    def is_browser(self) -> bool:
        return self.process.lower() in BROWSER_PROCESSES

    @property
    def stem(self) -> str:
        return os.path.splitext(self.process)[0].lower()


# ---------------------------------------------------------------- 枚举窗口
def _is_app_window(hwnd: int) -> bool:
    try:
        if not win32gui.IsWindowVisible(hwnd) or is_cloaked(hwnd) or is_windows_mcp_window(hwnd):
            return False
        if not win32gui.GetWindowText(hwnd).strip():
            return False
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex_style & win32con.WS_EX_TOOLWINDOW:
            return False
        owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
        return not owner or bool(ex_style & win32con.WS_EX_APPWINDOW)
    except Exception:
        return False


def _process_name(pid: int) -> str:
    try:
        import psutil

        return psutil.Process(pid).name()
    except Exception:
        return ""


def _process_path(pid: int) -> str:
    try:
        import psutil

        return psutil.Process(pid).exe()
    except Exception:
        return ""


def _process_aumid(pid: int) -> str:
    """打包应用（商店版记事本、终端等）进程的 AppUserModelID；普通 Win32 程序为空。"""
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        length = ctypes.c_uint32(256)
        buffer = ctypes.create_unicode_buffer(256)
        if _kernel32.GetApplicationUserModelId(handle, ctypes.byref(length), buffer) == 0:
            return buffer.value
        return ""
    except Exception:
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def _window_aumid(hwnd: int) -> str:
    """窗口自己声明的 AppUserModelID（Chrome/Edge 等会设置）；没有时为空。"""
    try:
        from win32com.propsys import propsys, pscon

        store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
        return str(store.GetValue(pscon.PKEY_AppUserModel_ID).GetValue() or "")
    except Exception:
        return ""


def _status(hwnd: int) -> Status:
    if win32gui.IsIconic(hwnd):
        return Status.MINIMIZED
    if ctypes.windll.user32.IsZoomed(hwnd):  # win32gui 没有 IsZoomed
        return Status.MAXIMIZED
    return Status.NORMAL


def list_app_windows() -> list[AppWindow]:
    """按 Z 序（从前到后）列出应用窗口。只用 Win32，任何线程都可以调。"""
    handles: list[int] = []

    def visit(hwnd, _):
        if _is_app_window(hwnd):
            handles.append(hwnd)
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:
        logger.debug("EnumWindows failed", exc_info=True)
    try:
        foreground = win32gui.GetAncestor(win32gui.GetForegroundWindow(), win32con.GA_ROOT)
    except Exception:
        foreground = 0
    windows = []
    for hwnd in handles:
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            windows.append(
                AppWindow(
                    handle=hwnd,
                    name=clean_title(win32gui.GetWindowText(hwnd)),
                    process=_process_name(pid),
                    pid=pid,
                    status=_status(hwnd),
                    window_aumid=_window_aumid(hwnd),
                    process_aumid=_process_aumid(pid),
                    foreground=hwnd == foreground,
                    exe_path=_process_path(pid),
                )
            )
        except Exception:
            continue  # 枚举途中关掉的窗口
    return windows


# ---------------------------------------------------------------- 浏览器标签页
def browser_tabs(hwnd: int) -> list[Tab]:
    """浏览器窗口里的标签页（UIA，须在 UIA 线程上）。读不到时返回空列表。"""
    try:
        import windows_mcp.uia as uia
        from windows_mcp.uia.core import _AutomationClient

        automation = _AutomationClient.instance().IUIAutomation
        root = automation.ElementFromHandle(hwnd)
        condition = automation.CreatePropertyCondition(
            uia.PropertyId.ControlTypeProperty, uia.ControlType.TabItemControl
        )
        found = root.FindAll(uia.TreeScope.TreeScope_Descendants, condition)
        tabs = []
        for index in range(found.Length if found else 0):
            element = found.GetElement(index)
            name = _TAB_SUFFIX.sub("", clean_title(element.CurrentName))
            try:
                selected = bool(
                    element.GetCurrentPropertyValue(uia.PropertyId.SelectionItemIsSelectedProperty)
                )
            except Exception:
                selected = False
            tabs.append(Tab(name=name, selected=selected, element=element))
        return tabs
    except Exception:
        logger.debug("Reading browser tabs failed for %s", hwnd, exc_info=True)
        return []


def select_tab(tab: Tab) -> bool:
    """把标签页切到前面（UIA，不动鼠标）。依次试 SelectionItem.Select、Invoke、默认动作，读回确认。

    每次尝试前确认 AI 仍持有控制权：用户中途接管时抛出 ControlBlocked（不被下面的 except 吞掉）。
    """
    import windows_mcp.uia as uia
    from windows_mcp.desktop.control import get_controller

    element = tab.element
    if element is None:
        return False

    def selected() -> bool:
        try:
            return bool(
                element.GetCurrentPropertyValue(uia.PropertyId.SelectionItemIsSelectedProperty)
            )
        except Exception:
            return False

    for pattern_id, method in (
        (uia.PatternId.SelectionItemPattern, "Select"),
        (uia.PatternId.InvokePattern, "Invoke"),
        (uia.PatternId.LegacyIAccessiblePattern, "DoDefaultAction"),
    ):
        get_controller().checkpoint_current()
        try:
            raw = element.GetCurrentPattern(pattern_id)
            if not raw:
                continue
            getattr(uia.CreatePattern(pattern_id, raw), method)()
        except Exception:
            continue
        if selected():
            return True
    return selected()


# ---------------------------------------------------------------- 输出
def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_windows(windows: list[AppWindow], tabs: dict[int, list[Tab]] | None = None) -> str:
    if not windows:
        return "No application windows are open."
    tabs = tabs or {}
    lines = [
        "Open windows, front (most recent) to back; * = foreground. Act on one with "
        'App(mode="switch", name=<title, program or tab>) or Find/Element(window=<title or program>):'
    ]
    for window in windows:
        state = "" if window.status == Status.NORMAL else f" [{window.status.value.lower()}]"
        mark = "*" if window.foreground else " "
        lines.append(f"{mark} {window.name} — {window.process or '?'}{state} (handle {window.handle})")
        window_tabs = tabs.get(window.handle)
        if window_tabs:
            shown = [
                f"[{_clip(t.name, 40)}]" + ("*" if t.selected else "")
                for t in window_tabs[:MAX_TABS_LISTED]
            ]
            more = (
                f" +{len(window_tabs) - MAX_TABS_LISTED} more"
                if len(window_tabs) > MAX_TABS_LISTED
                else ""
            )
            lines.append(f"    tabs ({len(window_tabs)}, * = shown): " + " ".join(shown) + more)
    return "\n".join(lines)


# ---------------------------------------------------------------- 按名字找
def find_target(
    name: str,
    windows: list[AppWindow],
    tabs_of: Callable[[AppWindow], list[Tab]] | None = None,
) -> AppWindow | None:
    """App(mode="switch") 的目标：返回窗口（命中标签页时带 tab），找不到返回 None。"""
    query = normalize(name)
    if not query:
        return None
    if query.isdigit():
        # 先当句柄找；没有这个句柄就当普通名字（标题可能就是 “2026” 之类）
        handle = int(query)
        hit = next((w for w in windows if w.handle == handle), None)
        if hit is not None:
            return hit
    query_stem = query[:-4] if query.endswith(".exe") else query

    tiers: list[Callable[[AppWindow], bool]] = [
        lambda w: normalize(w.name) == query,
        lambda w: query in normalize(w.name),
        lambda w: w.stem == query_stem,
    ]
    for matches in tiers:
        hit = next((w for w in windows if matches(w)), None)
        if hit is not None:
            return hit
    if tabs_of is not None:
        for window in windows:
            if not window.is_browser:
                continue
            for tab in tabs_of(window):
                if query in normalize(tab.name):
                    return replace(window, tab=tab)
    try:
        from fuzzywuzzy import fuzz

        scored = [(fuzz.WRatio(query, normalize(w.name)), -i, w) for i, w in enumerate(windows)]
        best = max(scored, key=lambda item: item[:2], default=None)
        if best is not None and best[0] >= FUZZY_CUTOFF:
            return best[2]
    except Exception:
        pass
    return None


def _shortcut_target(path: str) -> str:
    """开始菜单 .lnk 指向的 exe；解析不了时返回空串。"""
    try:
        import pythoncom
        from win32com.shell import shell

        link = pythoncom.CoCreateInstance(
            shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
        )
        link.QueryInterface(pythoncom.IID_IPersistFile).Load(path)
        return link.GetPath(shell.SLGP_RAWPATH)[0] or ""
    except Exception:
        return ""


def running_windows(windows: list[AppWindow], display_name: str, app_id: str) -> list[AppWindow]:
    """开始菜单里的某个程序（显示名 + AppID 或路径）已经开着的窗口，按 Z 序。

    路径类程序按进程映像的完整路径比较（同名 exe 可能装在不同目录）；读不到进程路径时才退回比较
    文件名；python/java 等通用宿主只凭进程不算数（同一个 exe 跑着不同的程序），只能靠标题。
    """
    app_id = app_id or ""
    exe_path = ""
    if "\\" in app_id or "/" in app_id or os.path.splitext(app_id)[1].lower() in (".exe", ".lnk"):
        target = _shortcut_target(app_id) if app_id.lower().endswith(".lnk") else app_id
        exe_path = os.path.normcase(os.path.abspath(os.path.expandvars(target))) if target else ""
        app_id = ""
    exe_name = os.path.basename(exe_path)
    if exe_name in GENERIC_HOSTS:
        exe_path = exe_name = ""
    wanted_title = normalize(display_name)
    hits = []
    for window in windows:
        if app_id:
            if (
                window.window_aumid == app_id
                or window.window_aumid.startswith(app_id + ".")
                or window.process_aumid == app_id
            ):
                hits.append(window)
                continue
            if window.window_aumid or window.process_aumid:
                continue  # 窗口明确属于别的应用：不再按标题兜底
        elif exe_path:
            if window.exe_path:
                if os.path.normcase(window.exe_path) == exe_path:
                    hits.append(window)
                continue  # 进程路径明确：相同就是，不同就不是，不再按标题兜底
            if window.process.lower() == exe_name:
                hits.append(window)
                continue
        if wanted_title:
            title = normalize(window.name)
            if title == wanted_title or title.endswith(" - " + wanted_title):
                hits.append(window)
    return hits
