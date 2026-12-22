"""在单个窗口里按条件定位 UI 控件：原生 UIA 条件查找 + 自动等待 + 短引用缓存。

借鉴 DrissionPage 的元素定位思路，并映射到 UI Automation：
- 定位条件交给 UIA 的 FindAll 在目标进程里一次筛完（DrissionPage 把定位交给浏览器的 XPath/CSS），
  并用缓存请求一次带回要用的全部属性，避免逐个属性跨进程读取；
- 找不到就按超时反复重试（DrissionPage 的 wait_until），重试间隔随单次查找耗时自适应，避免压垮慢程序；
- 找到的控件给一个短引用（e1、e2…），后续操作直接引用；控件失效时按原条件自动重新定位。

本模块里的 UIA 调用都必须在专用 UIA 线程上执行（工具用 run_sync_in_thread=False 注册即可）。
"""

from __future__ import annotations

import ctypes
import os
import re
import time
from collections import OrderedDict
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Any, Callable

import win32con
import win32gui
import win32process
from _ctypes import COMError
from psutil import Process

import windows_mcp.uia as uia
from windows_mcp.uia.core import _AutomationClient

P = uia.PropertyId

# PropertyConditionFlags：忽略大小写 / 子串匹配（子串匹配需要 Windows 10 1809 及以上）
_IGNORE_CASE = 1
_MATCH_SUBSTRING = 2

# 两次查找之间至少间隔多久；单次查找更慢时就按单次耗时等待，最多占一半时间
POLL_GAP = 0.1

# 英文控件类型名（小写、去掉 Control 后缀）→ UIA ControlType 编号
_CONTROL_TYPES: dict[str, int] = {
    attr[: -len("Control")].lower(): value
    for attr, value in vars(uia.ControlType).items()
    if attr.endswith("Control") and isinstance(value, int)
}

# 大模型常用的叫法 → 规范类型名
_CONTROL_TYPE_ALIASES = {
    "textbox": "edit",
    "textfield": "edit",
    "input": "edit",
    "link": "hyperlink",
    "radio": "radiobutton",
    "dropdown": "combobox",
    "label": "text",
    "static": "text",
}

# 不给任何筛选条件时列出的“可交互”控件类型，也用于多个匹配时的优选
INTERACTIVE_TYPES = frozenset(
    uia.ControlType.__dict__[name]
    for name in (
        "ButtonControl",
        "CheckBoxControl",
        "ComboBoxControl",
        "EditControl",
        "HyperlinkControl",
        "ListItemControl",
        "MenuItemControl",
        "RadioButtonControl",
        "SplitButtonControl",
        "TabItemControl",
        "TreeItemControl",
        "DataItemControl",
        "SliderControl",
        "SpinnerControl",
        "DocumentControl",
    )
)

# 是否支持某个模式（缓存属性）→ 对外显示的能力名
_PATTERN_FLAGS = (
    (P.IsInvokePatternAvailableProperty, "invoke"),
    (P.IsValuePatternAvailableProperty, "value"),
    (P.IsTogglePatternAvailableProperty, "toggle"),
    (P.IsSelectionItemPatternAvailableProperty, "select"),
    (P.IsExpandCollapsePatternAvailableProperty, "expand"),
    (P.IsScrollItemPatternAvailableProperty, "scroll"),
    (P.IsTextPatternAvailableProperty, "text"),
)

# 一次 FindAllBuildCache 要带回的属性
_CACHED_PROPERTIES = (
    P.NameProperty,
    P.ControlTypeProperty,
    P.AutomationIdProperty,
    P.ClassNameProperty,
    P.BoundingRectangleProperty,
    P.IsEnabledProperty,
    P.IsOffscreenProperty,
    P.HasKeyboardFocusProperty,
    P.NativeWindowHandleProperty,
    P.RuntimeIdProperty,
    P.IsPasswordProperty,
    P.ValueIsReadOnlyProperty,
    P.ToggleToggleStateProperty,
    P.SelectionItemIsSelectedProperty,
    P.ExpandCollapseExpandCollapseStateProperty,
) + tuple(pid for pid, _ in _PATTERN_FLAGS)

_TOGGLE_NAMES = {0: "unchecked", 1: "checked", 2: "mixed"}
_EXPAND_NAMES = {0: "collapsed", 1: "expanded", 2: "partially expanded"}


# ---------------------------------------------------------------- 小工具
def automation():
    """进程共享的 IUIAutomation 对象（在 UIA 线程里创建和使用）。"""
    return _AutomationClient.instance().IUIAutomation


_cache_request = None


def cache_request():
    """FindAllBuildCache / BuildUpdatedCache 共用的缓存请求，第一次用时创建。"""
    global _cache_request
    if _cache_request is None:
        request = automation().CreateCacheRequest()
        for pid in _CACHED_PROPERTIES:
            request.AddProperty(pid)
        _cache_request = request
    return _cache_request


def clip(text: object, limit: int) -> str:
    """截断过长的文本，换行压成空格，方便单行显示。"""
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def type_name(control_type: int) -> str:
    """UIA 控件类型编号 → 简短英文名（Button、Edit…）。"""
    name = uia.ControlTypeNames.get(control_type, "")
    return name[: -len("Control")] if name.endswith("Control") else (name or "Unknown")


def resolve_control_type(text: str) -> int | None:
    """把用户写的控件类型转成 UIA 编号。

    支持 Button / button / ButtonControl / 常见别名（textbox、link…）。
    非 ASCII 的写法（如“按钮”）返回 None，由调用方按本地化类型名匹配；
    不认识的英文名直接报错并列出可选值，免得静默地什么都找不到。
    """
    key = re.sub(r"[\s_\-]", "", text).lower()
    if key.endswith("control") and key != "control":
        key = key[: -len("control")]
    key = _CONTROL_TYPE_ALIASES.get(key, key)
    if key in _CONTROL_TYPES:
        return _CONTROL_TYPES[key]
    if text.isascii():
        valid = ", ".join(sorted(type_name(v) for v in _CONTROL_TYPES.values()))
        raise ValueError(f"Unknown control_type {text!r}. Use one of: {valid}.")
    return None


# ---------------------------------------------------------------- 窗口
@dataclass
class TopWindow:
    hwnd: int
    title: str
    pid: int


@dataclass
class WindowTarget:
    """要在其中查找控件的顶层窗口。"""

    hwnd: int
    title: str
    process: str = ""
    matched: int = 1  # 有几个窗口符合 window 参数（>1 时取前台或最上层的那个）

    def describe(self) -> str:
        extra = [f"hwnd {self.hwnd}"]
        if self.process:
            extra.append(self.process)
        if self.matched > 1:
            extra.append(f"1 of {self.matched} matching windows")
        return f'"{clip(self.title, 60)}" ({", ".join(extra)})'


def _is_cloaked(hwnd: int) -> bool:
    """被 DWM 隐藏的窗口（挂起的 UWP、别的虚拟桌面）虽然“可见”，用户看不到，要排除。"""
    cloaked = ctypes.c_int(0)
    try:
        result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
        )
    except OSError, AttributeError:
        return False
    return result == 0 and cloaked.value != 0


def list_top_windows() -> list[TopWindow]:
    """按 Z 序（最上层在前）列出可见、未被隐藏的顶层窗口（不含本服务自己的提示层窗口）。"""
    handles: list[int] = []

    def collect(hwnd, _):
        handles.append(hwnd)
        return True

    win32gui.EnumWindows(collect, None)
    own_pid = os.getpid()
    windows = []
    for hwnd in handles:
        try:
            if not win32gui.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
                continue
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if pid == own_pid:
                continue
            title = win32gui.GetWindowText(hwnd)
        except Exception:
            continue  # 枚举途中窗口被关掉了
        windows.append(TopWindow(hwnd=hwnd, title=title, pid=pid))
    return windows


def process_name(pid: int) -> str:
    try:
        return Process(pid).name()
    except Exception:
        return ""


def match_window(
    spec: str,
    windows: list[TopWindow],
    foreground: int,
    name_of_pid: Callable[[int], str] = process_name,
) -> tuple[TopWindow | None, int]:
    """按标题（先完全相同、再包含）或进程名挑窗口；多个时优先前台窗口，否则取最上层的。

    返回 (窗口, 匹配个数)，没有匹配时返回 (None, 0)。
    """
    key = spec.strip().casefold()

    def prefer(candidates: list[TopWindow]) -> tuple[TopWindow, int]:
        for window in candidates:
            if window.hwnd == foreground:
                return window, len(candidates)
        return candidates[0], len(candidates)

    exact = [w for w in windows if w.title.casefold() == key]
    if exact:
        return prefer(exact)
    partial = [w for w in windows if w.title and key in w.title.casefold()]
    if partial:
        return prefer(partial)
    exe = key[: -len(".exe")] if key.endswith(".exe") else key
    names: dict[int, str] = {}
    by_process = []
    for window in windows:
        if window.pid not in names:
            names[window.pid] = name_of_pid(window.pid).casefold()
        current = names[window.pid]
        if current == exe or current == exe + ".exe":
            by_process.append(window)
    if by_process:
        titled = [w for w in by_process if w.title]
        return prefer(titled or by_process)
    return None, 0


def resolve_window(spec: str | int | None) -> WindowTarget:
    """把 window 参数解析成顶层窗口：None=前台窗口，数字=窗口句柄，其他=标题片段或进程名。"""
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            raise LookupError(
                "There is no foreground window right now; pass window=<title or process>."
            )
        return WindowTarget(hwnd=hwnd, title=win32gui.GetWindowText(hwnd), process=_pid_name(hwnd))

    if isinstance(spec, bool):
        raise ValueError("window must be a title, a process name or a window handle")
    handle = None
    if isinstance(spec, int):
        handle = spec
    elif re.fullmatch(r"\s*(0[xX][0-9a-fA-F]+|\d+)\s*", spec):
        handle = int(spec.strip(), 0)
    if handle is not None:
        if not win32gui.IsWindow(handle):
            raise LookupError(f"Window handle {handle} does not exist (the window was closed?).")
        return WindowTarget(
            hwnd=handle, title=win32gui.GetWindowText(handle), process=_pid_name(handle)
        )

    windows = list_top_windows()
    window, count = match_window(spec, windows, win32gui.GetForegroundWindow())
    if window is None:
        titles = [f'"{clip(w.title, 40)}"' for w in windows if w.title.strip()][:12]
        raise LookupError(
            f"No window matches {spec!r} (by title or process name). "
            f"Open windows: {', '.join(titles) or 'none'}."
        )
    return WindowTarget(
        hwnd=window.hwnd, title=window.title, process=process_name(window.pid), matched=count
    )


def _pid_name(hwnd: int) -> str:
    try:
        return process_name(win32process.GetWindowThreadProcessId(hwnd)[1])
    except Exception:
        return ""


def window_state_note(hwnd: int) -> str:
    """窗口最小化或被模态对话框禁用时给一句提示，否则返回空串。"""
    try:
        if win32gui.IsIconic(hwnd):
            return "window is minimized"
        if not win32gui.IsWindowEnabled(hwnd):
            popup = win32gui.GetWindow(hwnd, win32con.GW_ENABLEDPOPUP)
            if popup and popup != hwnd:
                return f'window is disabled: modal dialog "{clip(win32gui.GetWindowText(popup), 40)}" is open'
            return "window is disabled"
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------- 查询条件
@dataclass(frozen=True)
class ElementQuery:
    """控件筛选条件，各项之间是“并且”关系；全空时表示“窗口里可见的可交互控件”。"""

    name: str | None = None
    control_type: str | None = None
    automation_id: str | None = None
    class_name: str | None = None
    exact: bool = False

    def is_empty(self) -> bool:
        return not (self.has_name() or self.control_type or self.automation_id or self.class_name)

    def has_name(self) -> bool:
        # 子串模式下空名字等于没限制；完全匹配模式下 "" 表示“名字为空的控件”
        return self.name is not None and (self.name != "" or self.exact)

    def describe(self) -> str:
        parts = []
        if self.has_name():
            parts.append(f'name{"=" if self.exact else "~"}"{self.name}"')
        if self.control_type:
            parts.append(f"control_type={self.control_type}")
        if self.automation_id:
            parts.append(f'automation_id="{self.automation_id}"')
        if self.class_name:
            parts.append(f'class_name="{self.class_name}"')
        return " ".join(parts) or "(visible interactive controls)"


def _and_all(ia, conditions: list) -> Any:
    result = conditions[0]
    for condition in conditions[1:]:
        result = ia.CreateAndCondition(result, condition)
    return result


def _or_all(ia, conditions: list) -> Any:
    result = conditions[0]
    for condition in conditions[1:]:
        result = ia.CreateOrCondition(result, condition)
    return result


def build_condition(query: ElementQuery, ia=None) -> tuple[Any, bool]:
    """生成原生 UIA 条件。返回 (条件, 是否还要在 Python 里按名字过滤)。

    名字子串匹配用 CreatePropertyConditionEx(MatchSubstring|IgnoreCase)；
    老系统不支持子串标志时退回“先不按名字筛、取回后再过滤”。
    """
    ia = ia or automation()
    parts = []
    filter_name_in_python = False
    if query.has_name():
        flags = _IGNORE_CASE if query.exact else _IGNORE_CASE | _MATCH_SUBSTRING
        try:
            parts.append(ia.CreatePropertyConditionEx(P.NameProperty, query.name, flags))
        except COMError:
            filter_name_in_python = True
    if query.control_type:
        control_type = resolve_control_type(query.control_type)
        if control_type is not None:
            parts.append(ia.CreatePropertyCondition(P.ControlTypeProperty, control_type))
        else:
            parts.append(
                ia.CreatePropertyConditionEx(
                    P.LocalizedControlTypeProperty, query.control_type.strip(), _IGNORE_CASE
                )
            )
    if query.automation_id:
        parts.append(ia.CreatePropertyCondition(P.AutomationIdProperty, query.automation_id))
    if query.class_name:
        parts.append(
            ia.CreatePropertyConditionEx(P.ClassNameProperty, query.class_name, _IGNORE_CASE)
        )
    if query.is_empty():
        # 没给条件：只列屏幕上可见的可交互控件，相当于单个窗口的轻量 Snapshot
        type_conditions = [
            ia.CreatePropertyCondition(P.ControlTypeProperty, ct)
            for ct in sorted(INTERACTIVE_TYPES)
        ]
        parts.append(_or_all(ia, type_conditions))
        parts.append(ia.CreatePropertyCondition(P.IsOffscreenProperty, False))
    if not parts:
        parts.append(ia.CreateTrueCondition())
    return _and_all(ia, parts), filter_name_in_python


def name_matches(name: str, query: ElementQuery) -> bool:
    """Python 端的名字匹配，和原生条件的语义一致（忽略大小写）。"""
    if not query.has_name():
        return True
    if query.exact:
        return name.casefold() == query.name.casefold()
    return query.name.casefold() in name.casefold()


# ---------------------------------------------------------------- 控件信息
@dataclass
class ElementInfo:
    """一次查找带回的控件快照（element 是 IUIAutomationElement，只能在 UIA 线程里用）。"""

    element: Any
    name: str
    control_type: int
    automation_id: str = ""
    class_name: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # left, top, right, bottom（物理像素）
    enabled: bool = True
    offscreen: bool = False
    focused: bool = False
    hwnd: int = 0
    runtime_id: tuple = ()
    password: bool = False
    read_only: bool = False
    patterns: frozenset = field(default_factory=frozenset)
    toggle_state: int | None = None
    selected: bool | None = None
    expand_state: int | None = None

    @property
    def identity(self) -> tuple:
        return self.runtime_id, self.name, self.control_type, self.automation_id, self.hwnd

    @property
    def type_name(self) -> str:
        return type_name(self.control_type)

    @property
    def has_rect(self) -> bool:
        left, top, right, bottom = self.rect
        return right > left and bottom > top

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.rect
        return (left + right) // 2, (top + bottom) // 2

    @property
    def interactive(self) -> bool:
        return self.control_type in INTERACTIVE_TYPES or bool(
            self.patterns & {"invoke", "toggle", "select", "expand", "value"}
        )

    def capabilities(self) -> list[str]:
        """控件原生支持的操作（不含任何控件都能做的鼠标点击）。"""
        caps = []
        if "invoke" in self.patterns:
            caps.append("invoke")
        if "value" in self.patterns and not self.read_only:
            caps.append("set_value")
        if "toggle" in self.patterns:
            caps.append("toggle")
        if "select" in self.patterns:
            caps.append("select")
        if "expand" in self.patterns:
            caps.append("expand/collapse")
        return caps

    def flags(self) -> list[str]:
        result = []
        if not self.enabled:
            result.append("disabled")
        if self.offscreen:
            result.append("offscreen")
        if self.focused:
            result.append("focused")
        if self.toggle_state is not None:
            result.append(_TOGGLE_NAMES.get(self.toggle_state, f"toggle={self.toggle_state}"))
        if self.selected:
            result.append("selected")
        if self.expand_state in _EXPAND_NAMES:
            result.append(_EXPAND_NAMES[self.expand_state])
        if self.password:
            result.append("password")
        return result


def _to_rect(value: Any) -> tuple[int, int, int, int]:
    # 缓存的 BoundingRectangle 是 (left, top, width, height) 浮点元组
    if isinstance(value, tuple) and len(value) == 4:
        left, top, width, height = (int(round(v)) for v in value)
        return left, top, left + width, top + height
    return 0, 0, 0, 0


def read_info(element: Any) -> ElementInfo:
    """从带缓存的元素里读出 ElementInfo（不再跨进程）。"""
    get = element.GetCachedPropertyValue
    patterns = frozenset(label for pid, label in _PATTERN_FLAGS if get(pid))
    runtime_id = get(P.RuntimeIdProperty)
    return ElementInfo(
        element=element,
        name=get(P.NameProperty) or "",
        control_type=int(get(P.ControlTypeProperty) or 0),
        automation_id=get(P.AutomationIdProperty) or "",
        class_name=get(P.ClassNameProperty) or "",
        rect=_to_rect(get(P.BoundingRectangleProperty)),
        enabled=bool(get(P.IsEnabledProperty)),
        offscreen=bool(get(P.IsOffscreenProperty)),
        focused=bool(get(P.HasKeyboardFocusProperty)),
        hwnd=int(get(P.NativeWindowHandleProperty) or 0),
        runtime_id=tuple(runtime_id) if isinstance(runtime_id, (tuple, list)) else (),
        password=bool(get(P.IsPasswordProperty)),
        read_only=bool(get(P.ValueIsReadOnlyProperty)) if "value" in patterns else False,
        patterns=patterns,
        # 不支持对应模式时缓存值只是默认值，不能当真
        toggle_state=int(get(P.ToggleToggleStateProperty)) if "toggle" in patterns else None,
        selected=bool(get(P.SelectionItemIsSelectedProperty)) if "select" in patterns else None,
        expand_state=(
            int(get(P.ExpandCollapseExpandCollapseStateProperty)) if "expand" in patterns else None
        ),
    )


def refresh_info(info: ElementInfo) -> ElementInfo | None:
    """重新读取控件的最新属性；控件已经不存在时返回 None。"""
    try:
        return read_info(info.element.BuildUpdatedCache(cache_request()))
    except COMError:
        return None


def find_all(root: Any, condition: Any) -> list[ElementInfo]:
    """在 root 的后代里按条件查找（一次跨进程调用带回全部属性），结果按控件树顺序排列。"""
    array = root.FindAllBuildCache(uia.TreeScope.TreeScope_Descendants, condition, cache_request())
    if not array:
        return []
    infos = []
    for i in range(array.Length):
        try:
            infos.append(read_info(array.GetElement(i)))
        except COMError:
            continue  # 取回途中控件消失了
    return infos


def element_value(info: ElementInfo, limit: int = 200) -> str | None:
    """读控件的值（ValuePattern），读不到返回 None。只在少数控件上调用，避免大文本拖慢查找。"""
    if "value" not in info.patterns or info.password:
        return None
    try:
        value = info.element.GetCurrentPropertyValue(P.ValueValueProperty)
    except COMError:
        return None
    return None if value is None else str(value)[:limit]


# ---------------------------------------------------------------- 遮挡（只看顶层窗口，代价很小）
def _is_click_through(hwnd: int) -> bool:
    """WS_EX_TRANSPARENT|WS_EX_LAYERED 的窗口（比如本服务的提示层）不挡鼠标。"""
    try:
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
    except Exception:
        return False
    needed = win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED
    return style & needed == needed


def root_of(hwnd: int) -> int:
    try:
        return win32gui.GetAncestor(hwnd, win32con.GA_ROOT) or hwnd
    except Exception:
        return hwnd


def covering_window(x: int, y: int, own_root: int) -> str | None:
    """(x, y) 处最上层的顶层窗口不是 own_root 时，返回挡住它的窗口标题。"""
    try:
        hit = win32gui.WindowFromPoint((x, y))
    except Exception:
        return None
    hit_root = root_of(hit) if hit else 0
    if not hit_root or hit_root == own_root or _is_click_through(hit_root):
        return None
    title = win32gui.GetWindowText(hit_root) or win32gui.GetClassName(hit_root)
    return clip(title, 40)


# ---------------------------------------------------------------- 查找 + 等待
@dataclass
class LocateResult:
    window: WindowTarget
    matches: list[ElementInfo]
    elapsed: float
    attempts: int


def locate(
    window_spec: str | int | None,
    query: ElementQuery,
    timeout: float,
    until: Callable[[list[ElementInfo]], bool] | None = None,
) -> LocateResult:
    """在窗口里查找控件，直到 until(结果) 为真（默认：至少找到一个）或超时。

    窗口暂时不存在（比如程序刚启动）也会一直等到超时；超时后窗口仍不存在就抛 LookupError。
    超时返回最后一次的结果（可能为空），由调用方决定怎么报错。
    """
    condition, filter_name = build_condition(query)
    ready = until or (lambda found: bool(found))
    started = time.perf_counter()
    deadline = started + max(0.0, timeout)
    attempts = 0
    target: WindowTarget | None = None
    matches: list[ElementInfo] = []
    window_error: Exception | None = None
    while True:
        attempts += 1
        attempt_started = time.perf_counter()
        try:
            target = resolve_window(window_spec)
            window_error = None
            root = automation().ElementFromHandle(target.hwnd)
            matches = find_all(root, condition)
            if filter_name:
                matches = [m for m in matches if name_matches(m.name, query)]
        except LookupError as exc:  # 窗口还没出现
            window_error, matches = exc, []
        except COMError:  # 窗口正在关闭或重建
            matches = []
        if ready(matches):
            break
        now = time.perf_counter()
        if now >= deadline:
            break
        spent = now - attempt_started
        time.sleep(min(max(POLL_GAP, spent), deadline - now))
    if window_error is not None or target is None:
        raise window_error or LookupError("Window not found.")
    return LocateResult(target, matches, time.perf_counter() - started, attempts)


def not_found_message(result: LocateResult, query: ElementQuery, timeout: float) -> str:
    """找不到时的报错：说明找了什么、等了多久，再列几个窗口里可见的控件做线索。"""
    message = (
        f"No element matching {query.describe()} in window {result.window.describe()} "
        f"after {timeout:g}s."
    )
    note = window_state_note(result.window.hwnd)
    if note:
        message += f" Note: {note}."
    if not query.is_empty():
        try:
            root = automation().ElementFromHandle(result.window.hwnd)
            inventory = find_all(root, build_condition(ElementQuery())[0])
            names = [f'{i.type_name} "{clip(i.name, 24)}"' for i in inventory if i.name.strip()][
                :10
            ]
            if names:
                message += " Visible controls include: " + ", ".join(names) + "."
        except COMError:
            pass
    return message + " Call Find with fewer filters to explore the window."


# ---------------------------------------------------------------- 多个匹配时选哪个
class AmbiguousMatch(LookupError):
    """多个控件都符合条件，又没法自动判断该用哪个。"""


# 动作需要的原生模式：多个匹配里只有一个支持时就选它
_ACTION_PATTERN = {
    "invoke": "invoke",
    "set_value": "value",
    "toggle": "toggle",
    "expand": "expand",
    "collapse": "expand",
}

# 这些动作更可能针对可交互控件（按钮、输入框…），而不是同名的文字标签
_INTERACTIVE_ACTIONS = {
    "click",
    "double_click",
    "right_click",
    "invoke",
    "focus",
    "type",
    "clear",
    "set_value",
}


def choose_element(
    matches: list[ElementInfo],
    query: ElementQuery,
    action: str | None = None,
    index: int | None = None,
) -> tuple[ElementInfo, str]:
    """从匹配结果里选出要操作的控件，返回 (控件, 选择说明)。

    index（从 1 开始，负数从末尾数）优先；否则逐步收窄：完全同名 → 支持动作所需的模式
    → 可交互类型 → 可见且可用。还剩多个就报歧义，并按原始序号列出候选，方便用 index 指定。
    """
    total = len(matches)
    if not matches:
        raise LookupError("no matches")
    if index is not None:
        if index == 0 or abs(index) > total:
            raise IndexError(
                f"index {index} is out of range: {total} element(s) match (index starts at 1)."
            )
        position = index - 1 if index > 0 else total + index
        return matches[position], f"#{position + 1} of {total} matches"
    if total == 1:
        return matches[0], ""

    pool = list(matches)
    steps: list[tuple[str, Callable[[ElementInfo], bool]]] = []
    if query.has_name() and not query.exact:
        wanted = query.name.casefold()
        steps.append(("exact-name", lambda m: m.name.casefold() == wanted))
    pattern = _ACTION_PATTERN.get(action or "")
    if pattern:
        steps.append((f"{pattern}-capable", lambda m: pattern in m.patterns))
    if action in _INTERACTIVE_ACTIONS:
        steps.append(("interactive", lambda m: m.interactive))
    steps.append(("visible+enabled", lambda m: m.enabled and not m.offscreen and m.has_rect))
    for label, keep in steps:
        narrowed = [m for m in pool if keep(m)]
        if len(narrowed) == 1:
            return narrowed[0], f"the only {label} one of {total} matches"
        if narrowed:
            pool = narrowed

    listed = []
    for info in pool[:8]:
        position = next(i for i, m in enumerate(matches) if m is info) + 1
        listed.append(f"[{position}] {format_element(None, info)}")
    more = f" (+{len(pool) - 8} more)" if len(pool) > 8 else ""
    best = "candidates" if len(pool) == total else f"{len(pool)} best candidates"
    raise AmbiguousMatch(
        f"{total} elements match {query.describe()}; {best}: "
        + "; ".join(listed)
        + more
        + ". Pass index=N (the number in brackets) or narrow with control_type/automation_id."
    )


# ---------------------------------------------------------------- 显示
def format_element(
    ref: str | None,
    info: ElementInfo,
    *,
    value: str | None = None,
    covered_by: str | None = None,
) -> str:
    """一行描述一个控件：[e1] Button "确定" at (100,200) id=1 [disabled] actions=invoke"""
    parts = []
    if ref:
        parts.append(f"[{ref}]")
    parts.append(f'{info.type_name} "{clip(info.name, 60)}"')
    if info.has_rect:
        x, y = info.center
        parts.append(f"at ({x},{y})")
    else:
        parts.append("(no screen position)")
    if info.automation_id:
        parts.append(f"id={clip(info.automation_id, 40)}")
    if value is not None:
        parts.append(f'value="{clip(value, 50)}"')
    flags = info.flags()
    if covered_by:
        flags.append(f'covered by "{covered_by}"')
    if flags:
        parts.append("[" + ", ".join(flags) + "]")
    caps = info.capabilities()
    if caps:
        parts.append("actions=" + ",".join(caps))
    return " ".join(parts)


# ---------------------------------------------------------------- 短引用缓存
@dataclass
class CachedElement:
    info: ElementInfo
    window: WindowTarget
    window_spec: str | int | None  # 原始 window 参数：窗口重建后按它重新找
    query: ElementQuery
    position: int  # 在当次结果里的位置（0 起），重新定位时的后备依据
    original_identity: tuple = field(init=False)

    def __post_init__(self) -> None:
        # 普通动作可以更新 info，严格引用始终从签发引用时的身份核对。
        self.original_identity = self.info.identity


class ElementCache:
    """Find/Element 返回的短引用 e1、e2… → 控件。容量有限，最旧的先淘汰。只在 UIA 线程里访问。"""

    def __init__(self, capacity: int = 256) -> None:
        self.capacity = capacity
        self._items: OrderedDict[str, CachedElement] = OrderedDict()
        self._next = 1

    def add(self, entry: CachedElement) -> str:
        ref = f"e{self._next}"
        self._next += 1
        self._items[ref] = entry
        while len(self._items) > self.capacity:
            self._items.popitem(last=False)
        return ref

    def get(self, ref: str) -> CachedElement | None:
        return self._items.get(ref.strip().lower())

    def update(self, ref: str, info: ElementInfo) -> None:
        entry = self.get(ref)
        if entry is not None:
            entry.info = info

    def clear(self) -> None:
        self._items.clear()


element_cache = ElementCache()


def relocate(entry: CachedElement, timeout: float) -> ElementInfo | None:
    """引用的控件失效后按原条件重新找：先认 RuntimeId，再认同一位置上同名同类型的控件。"""
    if win32gui.IsWindow(entry.window.hwnd):
        spec = entry.window.hwnd
    elif entry.window_spec is not None:
        spec = entry.window_spec
    else:
        # 当初用的是“前台窗口”，原窗口又已关闭：现在的前台窗口可能完全是另一个程序，不能乱找
        return None
    try:
        result = locate(spec, entry.query, timeout)
    except LookupError:
        return None
    if entry.info.runtime_id:
        for info in result.matches:
            if info.runtime_id == entry.info.runtime_id:
                return info
    if len(result.matches) == 1:
        return result.matches[0]
    if entry.position < len(result.matches):
        candidate = result.matches[entry.position]
        if candidate.name == entry.info.name and candidate.control_type == entry.info.control_type:
            return candidate
    return None
