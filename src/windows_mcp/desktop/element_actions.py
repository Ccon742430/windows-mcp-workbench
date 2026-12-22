"""对定位到的控件执行操作（借鉴 DrissionPage 的 Clicker.left() 与 input()，映射到 UI Automation）。

- 有原生模式的动作（invoke / set_value / clear / toggle / select / expand / collapse / focus）先走 UIA 模式：
  不动鼠标键盘、不经过剪贴板和输入法，做完读回验证；不支持或验证失败再退回真实鼠标键盘。
- 真实鼠标操作照搬 DrissionPage 的点击流程：窗口切到前台（最小化先还原）→ 滚动到可见 → 等位置稳定
  → 找一个确实命中控件本身的点（中心被挡就换点；DrissionPage 随机取点再用 getNodeForLocation 校验，
  这里用 ElementFromPoint 校验）→ 真实点击；整块都被挡住时能 Invoke 就退回 Invoke
  （DrissionPage 退回 JS 点击），否则说清楚是谁挡住了。

本模块里的 UIA 调用都必须在专用 UIA 线程上执行。
"""

from __future__ import annotations

import re
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

import win32con
import win32gui
from _ctypes import COMError

import windows_mcp.uia as uia
from windows_mcp.desktop import after_state
from windows_mcp.desktop.control import get_controller
from windows_mcp.desktop.element_locator import (
    ElementInfo,
    WindowTarget,
    automation,
    clip,
    covering_window,
    find_all,
    format_element,
    refresh_info,
    root_of,
    type_name,
    window_state_note,
)
from windows_mcp.uia.core import _AutomationClient

ACTIONS = (
    "click",
    "double_click",
    "right_click",
    "invoke",
    "focus",
    "set_value",
    "type",
    "clear",
    "toggle",
    "select",
    "expand",
    "collapse",
    "scroll_into_view",
    "get_value",
)

# 这些动作要等控件可用（IsEnabled）才执行
NEEDS_ENABLED = frozenset(ACTIONS) - {"get_value", "scroll_into_view"}

# 点击点候选：先中心，再四周（相对控件宽高的比例）
_POINT_RATIOS = (
    (0.5, 0.5),
    (0.5, 0.25),
    (0.5, 0.75),
    (0.25, 0.5),
    (0.75, 0.5),
    (0.25, 0.25),
    (0.75, 0.25),
    (0.25, 0.75),
    (0.75, 0.75),
)

_TOGGLE_WORDS = {
    "on": 1,
    "true": 1,
    "checked": 1,
    "check": 1,
    "1": 1,
    "yes": 1,
    "off": 0,
    "false": 0,
    "unchecked": 0,
    "uncheck": 0,
    "0": 0,
    "no": 0,
}
_TOGGLE_NAMES = {0: "unchecked", 1: "checked", 2: "mixed"}
_EXPAND_NAMES = {
    0: "collapsed",
    1: "expanded",
    2: "partially expanded",
    3: "a leaf (cannot expand)",
}
_STATE_SYSTEM_CHECKED = 0x10

# Win32 标准控件的变更通知码（WM_COMMAND 的高字）
_EN_CHANGE = 0x0300
_CBN_SELCHANGE = 1
_CBN_EDITCHANGE = 5
_LBN_SELCHANGE = 1
_ES_MULTILINE = 0x0004
_LBS_NOTIFY = 0x0001
_CB_GETCURSEL = 0x0147
_SMTO_ABORTIFHUNG = 0x0002

# 读值时的最大长度
_GET_VALUE_LIMIT = 2000


class ActionError(ValueError):
    """动作无法完成（会作为工具错误返回给大模型）。"""


class Covered(Exception):
    """控件上找不到一个不被遮挡的点。"""

    def __init__(self, blocker: str):
        super().__init__(blocker)
        self.blocker = blocker


@dataclass
class Located:
    """已定位、准备操作的控件。"""

    info: ElementInfo
    window: WindowTarget
    ref: str = ""
    note: str = ""  # 多个匹配时是怎么选中的


# ---------------------------------------------------------------- 小工具
def get_pattern(element: Any, pattern_id: int):
    """取控件的某个 UIA 模式（包装好的对象），不支持时返回 None。"""
    try:
        raw = element.GetCurrentPattern(pattern_id)
    except COMError:
        return None
    if not raw:
        return None
    try:
        return uia.CreatePattern(pattern_id, raw)
    except COMError, ValueError, KeyError:
        return None


def normalize_text(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def same_text(actual: str | None, expected: str) -> bool:
    return normalize_text(actual) == normalize_text(expected)


def adapt_newlines(text: str, info: ElementInfo) -> str:
    """Win32 的 Edit/RichEdit 只认 \\r\\n 换行，单独的 \\n 会显示成乱码方块。"""
    cls = info.class_name.lower()
    if cls == "edit" or cls.startswith("richedit"):
        return re.sub(r"(?<!\r)\n", "\r\n", text)
    return text


def parse_toggle_target(value: str | None) -> int | None:
    if value is None or not str(value).strip():
        return None
    key = str(value).strip().lower()
    if key not in _TOGGLE_WORDS:
        raise ActionError(f"toggle value must be 'on' or 'off', got {value!r}.")
    return _TOGGLE_WORDS[key]


def label(info: ElementInfo) -> str:
    return f'{info.type_name} "{clip(info.name, 40)}"'


def notify_win32_change(hwnd: int) -> str | None:
    """补发 Win32 标准控件的变更通知，返回发出的通知名；不适用时返回 None。

    UIA 模式（ValuePattern.SetValue、SelectionItemPattern.Select）改 Win32 下拉框、列表框、
    多行编辑框时，控件自己不会像用户操作那样给父窗口发 WM_COMMAND 通知，程序就“不认”这次修改
    （实测：下拉框/列表框的选中项变了，程序收不到 CBN_SELCHANGE/LBN_SELCHANGE）。
    这里照 DrissionPage 的做法（JS 改值后手动派发 change 事件）补发控件本该发出的那条通知。
    """
    try:
        if not hwnd or not win32gui.IsWindow(hwnd):
            return None
        cls = win32gui.GetClassName(hwnd).lower()
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        if cls == "edit":
            if not style & _ES_MULTILINE:
                return None  # 单行编辑框收到 WM_SETTEXT 时系统自己会发 EN_CHANGE
            code, name = _EN_CHANGE, "EN_CHANGE"
        elif cls == "combobox":
            if win32gui.SendMessage(hwnd, _CB_GETCURSEL, 0, 0) >= 0:
                code, name = _CBN_SELCHANGE, "CBN_SELCHANGE"
            else:
                code, name = _CBN_EDITCHANGE, "CBN_EDITCHANGE"
        elif cls == "listbox":
            if not style & _LBS_NOTIFY:
                return None  # 没有 LBS_NOTIFY 的列表框本来就不发通知
            code, name = _LBN_SELCHANGE, "LBN_SELCHANGE"
        else:
            return None
        parent = win32gui.GetParent(hwnd)
        if not parent:
            return None
        control_id = win32gui.GetDlgCtrlID(hwnd) & 0xFFFF
        win32gui.SendMessageTimeout(
            parent, win32con.WM_COMMAND, (code << 16) | control_id, hwnd, _SMTO_ABORTIFHUNG, 1000
        )
        return name
    except Exception:
        return None


def _checkpoint() -> None:
    """注入式操作前确认 AI 仍持有桌面控制权（用户接管时抛出 ControlBlocked）。"""
    get_controller().checkpoint_current()


def _record() -> None:
    get_controller().record_step_current()


# ---------------------------------------------------------------- 执行器
class ElementActor:
    """对一个已定位的控件执行一个动作，返回给大模型看的简短结果。"""

    def __init__(self, desktop: Any):
        self.desktop = desktop
        self.notes: list[str] = []

    def run(
        self,
        action: str,
        target: Located,
        value: str | None = None,
        clear: bool = False,
        press_enter: bool = False,
    ) -> str:
        if action not in ACTIONS:
            raise ActionError(f"Unknown action {action!r}. Use one of: {', '.join(ACTIONS)}.")
        self.notes = [target.note] if target.note else []
        before = target.info
        observe = not after_state.is_quiet() and action not in ("get_value", "scroll_into_view")
        before_fg = win32gui.GetForegroundWindow() if observe else 0
        handler = getattr(self, "_do_" + action)
        summary = handler(target, value=value, clear=clear, press_enter=press_enter)
        lines = [summary if action == "get_value" else summary + "."]
        if observe:
            after = self._observe(target, before, before_fg)
            if after:
                lines.append("After: " + "; ".join(after) + ".")
        if self.notes:
            lines.append("Notes: " + "; ".join(self.notes) + ".")
        return "\n".join(lines)

    # ------------------------------------------------ 事后观察（通用的“确认结果”）
    def _observe(self, target: Located, before: ElementInfo, before_fg: int) -> list[str]:
        changes = []
        after = refresh_info(target.info)
        if after is None:
            changes.append("the element is gone (its window or dialog probably closed)")
        else:
            target.info = after
            if after.name != before.name:
                changes.append(f'name "{clip(before.name, 30)}" -> "{clip(after.name, 30)}"')
            if after.enabled != before.enabled:
                changes.append("now enabled" if after.enabled else "now disabled")
        # 按顶层窗口比较（有的程序会把前台交给子控件）；目标窗口自己被切到前台是预期内的，不提
        foreground = root_of(win32gui.GetForegroundWindow() or 0)
        if (
            foreground
            and foreground != root_of(before_fg)
            and foreground != self._top_level(target)
        ):
            title = win32gui.GetWindowText(foreground) or win32gui.GetClassName(foreground)
            changes.append(f'foreground window is now "{clip(title, 50)}"')
        return changes

    # ------------------------------------------------ 真实鼠标前的准备（DrissionPage 点击流程）
    def _top_level(self, target: Located) -> int:
        """控件所在的顶层窗口（对话框里的控件就是那个对话框）。"""
        if target.info.hwnd:
            return root_of(target.info.hwnd)
        walker = _AutomationClient.instance().ViewWalker
        current = target.info.element
        try:
            for _ in range(25):
                current = walker.GetParentElement(current)
                if not current:
                    break
                hwnd = current.CurrentNativeWindowHandle
                if hwnd:
                    return root_of(hwnd)
        except COMError:
            pass
        return target.window.hwnd

    def _bring_to_front(self, root: int, force: bool = False) -> bool:
        """把窗口切到前台（最小化的先还原），返回是否做过还原。

        force=True 时即使它已是前台窗口也再提一次 Z 序：前台窗口仍可能被别的窗口压住一部分。
        """
        was_minimized = bool(win32gui.IsIconic(root))
        already_front = not was_minimized and win32gui.GetForegroundWindow() == root
        if already_front and not force:
            return False
        _checkpoint()
        self.desktop.bring_window_to_top(root)
        _record()
        deadline = time.perf_counter() + 1.0
        while win32gui.GetForegroundWindow() != root and time.perf_counter() < deadline:
            time.sleep(0.05)
        if win32gui.GetForegroundWindow() != root:
            self.notes.append("Windows did not let the window come to the front")
        elif was_minimized:
            self.notes.append("restored the minimized window")
        elif already_front:
            self.notes.append("raised the window above the one covering it")
        else:
            self.notes.append("brought the window to the front")
        return was_minimized

    def _fresh(self, target: Located) -> ElementInfo:
        info = refresh_info(target.info)
        if info is None:
            raise ActionError(f"{label(target.info)} disappeared before the action could run.")
        target.info = info
        return info

    def _scroll_if_needed(self, target: Located, root: int) -> None:
        info = target.info
        try:
            left, top, right, bottom = win32gui.GetWindowRect(root)
        except Exception:
            return
        x, y = info.center
        inside = info.has_rect and left <= x < right and top <= y < bottom
        if inside and not info.offscreen:
            return
        pattern = get_pattern(info.element, uia.PatternId.ScrollItemPattern)
        if pattern is None:
            return
        try:
            _checkpoint()
            pattern.ScrollIntoView(waitTime=0)
            _record()
        except COMError:
            return
        time.sleep(0.1)
        self.notes.append("scrolled it into view")
        self._fresh(target)

    @staticmethod
    def _wait_stable(element: Any, timeout: float) -> tuple[int, int, int, int]:
        """等控件位置稳定（DrissionPage 的 wait.stop_moving）：连续两次读到同一个矩形。"""

        def read():
            rect = element.CurrentBoundingRectangle
            return rect.left, rect.top, rect.right, rect.bottom

        previous = read()
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            time.sleep(0.05)
            current = read()
            if current == previous and current[2] > current[0] and current[3] > current[1]:
                return current
            previous = current
        return previous

    def _is_inside(self, hit: Any, info: ElementInfo) -> bool:
        """命中的元素是不是目标控件本身或它的子孙。"""
        if not hit:
            return False
        ia = automation()
        try:
            if ia.CompareElements(hit, info.element):
                return True
            if info.hwnd and hit.CurrentNativeWindowHandle == info.hwnd:
                return True  # 同一个 Win32 子窗口里的部件
            walker = _AutomationClient.instance().ViewWalker
            current = hit
            for _ in range(15):
                current = walker.GetParentElement(current)
                if not current:
                    return False
                if ia.CompareElements(current, info.element):
                    return True
        except COMError:
            return False
        return False

    def _blocker_at(self, x: int, y: int, info: ElementInfo, root: int) -> str | None:
        """(x, y) 处点下去能否点到控件：能点到返回 None，否则返回挡住它的东西。"""
        window = covering_window(x, y, root)
        if window:
            return f'window "{window}"'
        try:
            hit = automation().ElementFromPoint(wintypes.POINT(x, y))
        except COMError:
            return None  # 命中测试失败时以窗口层面的判断为准
        if self._is_inside(hit, info):
            return None
        try:
            return f'{type_name(hit.CurrentControlType)} "{clip(hit.CurrentName, 30)}"'
        except COMError:
            return "another element"

    def _clickable_point(self, info: ElementInfo, rect, root: int):
        left, top, right, bottom = rect
        if right <= left or bottom <= top:
            return None, "nothing (the element has no visible area)"
        vx, vy, vw, vh = uia.GetVirtualScreenRect()
        first_blocker = None
        for fx, fy in _POINT_RATIOS:
            x = left + int((right - left) * fx)
            y = top + int((bottom - top) * fy)
            if not (vx <= x < vx + vw and vy <= y < vy + vh):
                continue
            blocker = self._blocker_at(x, y, info, root)
            if blocker is None:
                return (x, y), None
            first_blocker = first_blocker or blocker
        return None, first_blocker or "the screen edge (the element is outside the visible desktop)"

    def _physical_point(self, target: Located) -> tuple[int, int]:
        """真实鼠标操作前的准备，返回要点的屏幕坐标；点不到时抛 Covered。"""
        root = self._top_level(target)
        if not win32gui.IsIconic(root) and not win32gui.IsWindowEnabled(root):
            raise ActionError(
                f"Cannot use the mouse on {label(target.info)}: {window_state_note(root)}."
            )
        restored = self._bring_to_front(root)
        self._fresh(target)
        self._scroll_if_needed(target, root)
        rect = self._wait_stable(target.info.element, 1.0 if restored else 0.4)
        point, blocker = self._clickable_point(target.info, rect, root)
        if point is None and blocker.startswith("window "):
            # 被别的顶层窗口压住：把目标窗口再提到最上面试一次（置顶窗口压住时这招无效）
            self._bring_to_front(root, force=True)
            rect = self._wait_stable(target.info.element, 0.4)
            point, blocker = self._clickable_point(target.info, rect, root)
        if point is None:
            raise Covered(blocker)
        return point

    def _point_or_fail(self, target: Located) -> tuple[int, int]:
        """键盘输入前要先点一下控件；点不到就报错（键盘输入没有 Invoke 那样的退路）。"""
        try:
            return self._physical_point(target)
        except Covered as exc:
            raise ActionError(
                f"Cannot reach {label(target.info)} with the mouse: it is covered by {exc.blocker}. "
                "Close or move that window/popup first."
            ) from None

    def _mouse(self, target: Located, button: str = "left", clicks: int = 1) -> str:
        verb = {(1, "left"): "click", (2, "left"): "double-click"}.get(
            (clicks, button), f"{button}-click"
        )
        try:
            x, y = self._physical_point(target)
        except Covered as exc:
            if button == "left" and clicks == 1 and "invoke" in target.info.patterns:
                self.notes.append(
                    f"the click point is covered by {exc.blocker}, so pressed it via InvokePattern"
                )
                self._invoke(target.info)
                return f"Invoked {label(target.info)} via InvokePattern"
            raise ActionError(
                f"Cannot {verb} {label(target.info)}: it is covered by {exc.blocker}. "
                "Close or move that window/popup, or use action='invoke' if the control supports it."
            ) from None
        self.desktop.click(loc=[x, y], button=button, clicks=clicks)
        return f"{verb.capitalize()}ed {label(target.info)} at ({x},{y}) with the mouse"

    def _invoke(self, info: ElementInfo) -> None:
        pattern = get_pattern(info.element, uia.PatternId.InvokePattern)
        if pattern is None:
            raise ActionError(f"{label(info)} does not support InvokePattern.")
        _checkpoint()
        pattern.Invoke(waitTime=0)
        _record()
        time.sleep(0.15)  # 给程序一点时间响应，事后观察才看得到变化

    def _read_back(self, info: ElementInfo, expected: str, exact: bool) -> bool | None:
        """读回 ValuePattern 的值做验证；读不到（无模式/密码框）返回 None。"""
        if info.password:
            return None
        pattern = get_pattern(info.element, uia.PatternId.ValuePattern)
        if pattern is None:
            return None
        try:
            actual = normalize_text(pattern.Value)
        except COMError:
            return None
        wanted = normalize_text(expected)
        return actual == wanted if exact else wanted in actual

    def _focused(self, info: ElementInfo) -> bool:
        try:
            return bool(info.element.CurrentHasKeyboardFocus)
        except COMError:
            return False

    def _press_enter(self, target: Located) -> None:
        """回车要发给控件本身：先把窗口切到前台并让控件拿到焦点。"""
        self._bring_to_front(self._top_level(target))
        try:
            _checkpoint()
            target.info.element.SetFocus()
            _record()
        except COMError:
            pass
        if not self._focused(target.info):
            x, y = self._point_or_fail(target)
            self.desktop.click(loc=[x, y], button="left", clicks=1)
        self.desktop.shortcut("Enter")
        self.notes.append("pressed Enter")

    def _notify(self, hwnd: int) -> None:
        name = notify_win32_change(hwnd)
        if name:
            self.notes.append(f"sent {name} so the app notices the change")

    def _container_hwnd(self, info: ElementInfo) -> int:
        """列表项自己没有窗口句柄：往上找最近的带句柄的祖先（Win32 列表框/下拉框）。"""
        if info.hwnd:
            return info.hwnd
        walker = _AutomationClient.instance().ViewWalker
        current = info.element
        try:
            for _ in range(4):
                current = walker.GetParentElement(current)
                if not current:
                    break
                hwnd = current.CurrentNativeWindowHandle
                if hwnd:
                    if win32gui.GetClassName(hwnd).lower() == "combolbox":
                        continue  # 下拉框弹出的列表，通知要发给下拉框本身
                    return hwnd
        except COMError:
            pass
        return 0

    @staticmethod
    def _verdict(verified: bool | None) -> str:
        if verified is None:
            return " (not read back)"
        return " (verified)" if verified else " (read-back value differs!)"

    # ------------------------------------------------ 各个动作
    def _do_click(self, target: Located, **_) -> str:
        return self._mouse(target)

    def _do_double_click(self, target: Located, **_) -> str:
        return self._mouse(target, "left", 2)

    def _do_right_click(self, target: Located, **_) -> str:
        return self._mouse(target, "right", 1)

    def _do_invoke(self, target: Located, **_) -> str:
        info = target.info
        if "invoke" in info.patterns:
            self._invoke(info)
            return f"Invoked {label(info)} via InvokePattern"
        legacy = get_pattern(info.element, uia.PatternId.LegacyIAccessiblePattern)
        default_action = ""
        if legacy is not None:
            try:
                default_action = legacy.DefaultAction or ""
            except COMError:
                default_action = ""
        if default_action:
            _checkpoint()
            legacy.DoDefaultAction(waitTime=0)
            _record()
            time.sleep(0.15)
            return f'Invoked {label(info)} via its default action "{default_action}"'
        self.notes.append("it has no InvokePattern, so it was clicked with the mouse")
        return self._mouse(target)

    def _do_focus(self, target: Located, **_) -> str:
        info = target.info
        try:
            _checkpoint()
            info.element.SetFocus()
            _record()
        except COMError:
            pass
        time.sleep(0.05)
        if self._focused(info):
            return f"Focused {label(info)} via UIA SetFocus"
        self.notes.append("UIA SetFocus did not take effect, so it was clicked")
        summary = self._mouse(target)
        return summary + (
            " and it now has keyboard focus"
            if self._focused(target.info)
            else " but it still has no focus"
        )

    def _do_set_value(
        self, target: Located, value: str | None = None, press_enter: bool = False, **_
    ) -> str:
        text = value or ""
        info = target.info
        method = None
        verified: bool | None = None
        if "value" in info.patterns and not info.read_only:
            pattern = get_pattern(info.element, uia.PatternId.ValuePattern)
            try:
                _checkpoint()
                pattern.SetValue(adapt_newlines(text, info), waitTime=0)
                _record()
                time.sleep(0.05)
                verified = self._read_back(info, text, exact=True)
                if verified is False:
                    actual = clip(pattern.Value, 40)
                    self.notes.append(
                        f'ValuePattern read back "{actual}", so the text was typed instead'
                    )
                else:
                    method = "ValuePattern (no keyboard, clipboard or IME involved)"
                    self._notify(info.hwnd)
            except (COMError, AttributeError) as exc:
                self.notes.append(
                    f"ValuePattern.SetValue failed ({clip(exc, 60)}), so the text was typed instead"
                )
        else:
            self.notes.append("no writable ValuePattern, so the text was typed with the keyboard")
        if method is None:
            x, y = self._point_or_fail(target)
            self.desktop.type(
                loc=(x, y), text=text, caret_position="idle", clear=True, press_enter=False
            )
            method = "keyboard"
            verified = self._read_back(target.info, text, exact=True)
        if press_enter:
            self._press_enter(target)
        shown = "[redacted]" if info.password or target.info.password else clip(text, 60)
        return f'Set {label(target.info)} to "{shown}" via {method}{self._verdict(verified)}'

    def _do_type(
        self,
        target: Located,
        value: str | None = None,
        clear: bool = False,
        press_enter: bool = False,
        **_,
    ) -> str:
        text = value or ""
        x, y = self._point_or_fail(target)
        self.desktop.type(
            loc=(x, y),
            text=text,
            caret_position="idle" if clear else "end",
            clear=clear,
            press_enter=press_enter,
        )
        # 回车后很多程序会清空输入框（比如发消息），这时没法读回验证
        verified = None if press_enter else self._read_back(target.info, text, exact=clear)
        action = "Replaced the text of" if clear else "Typed into"
        shown = "[redacted]" if target.info.password else clip(text, 60)
        return f'{action} {label(target.info)} with the keyboard: "{shown}"{self._verdict(verified)}'

    def _do_clear(self, target: Located, **_) -> str:
        info = target.info
        if "value" in info.patterns and not info.read_only:
            pattern = get_pattern(info.element, uia.PatternId.ValuePattern)
            try:
                _checkpoint()
                pattern.SetValue("", waitTime=0)
                _record()
                time.sleep(0.05)
                verified = self._read_back(info, "", exact=True)
                if verified is not False:
                    self._notify(info.hwnd)
                    return f"Cleared {label(info)} via ValuePattern{self._verdict(verified)}"
                self.notes.append("ValuePattern did not clear it, so used Ctrl+A and Backspace")
            except COMError, AttributeError:
                self.notes.append("ValuePattern.SetValue failed, so used Ctrl+A and Backspace")
        x, y = self._point_or_fail(target)
        self.desktop.type(loc=(x, y), text="", caret_position="idle", clear=True, press_enter=False)
        verified = self._read_back(target.info, "", exact=True)
        return f"Cleared {label(target.info)} with the keyboard{self._verdict(verified)}"

    def _do_toggle(self, target: Located, value: str | None = None, **_) -> str:
        info = target.info
        wanted = parse_toggle_target(value)
        pattern = get_pattern(info.element, uia.PatternId.TogglePattern)
        if pattern is not None:
            before = pattern.ToggleState
            if wanted is None:
                _checkpoint()
                pattern.Toggle(waitTime=0)
                _record()
                time.sleep(0.05)
                after = pattern.ToggleState
                result = f"Toggled {label(info)} via TogglePattern: {_TOGGLE_NAMES.get(before)} -> {_TOGGLE_NAMES.get(after)}"
                return result + ("" if after != before else " (the state did not change!)")
            for _attempt in range(3):
                if pattern.ToggleState == wanted:
                    break
                _checkpoint()
                pattern.Toggle(waitTime=0)
                _record()
                time.sleep(0.05)
            after = pattern.ToggleState
            if after != wanted:
                raise ActionError(
                    f"Could not make {label(info)} {_TOGGLE_NAMES[wanted]}; it is {_TOGGLE_NAMES.get(after)}."
                )
            if after == before:
                return f"{label(info)} was already {_TOGGLE_NAMES[after]}; nothing to do"
            return f"{label(info)} is now {_TOGGLE_NAMES[after]} via TogglePattern (was {_TOGGLE_NAMES.get(before)})"
        # 没有 TogglePattern：用 LegacyIAccessible 的“已选中”状态位判断，再用鼠标点
        checked = self._legacy_checked(info)
        if wanted is not None and checked is not None and int(checked) == wanted:
            return f"{label(info)} was already {_TOGGLE_NAMES[wanted]}; nothing to do"
        self.notes.append("no TogglePattern, so it was clicked with the mouse")
        summary = self._mouse(target)
        now = self._legacy_checked(target.info)
        if now is not None:
            summary += f"; it is now {_TOGGLE_NAMES[int(now)]}"
        return summary

    @staticmethod
    def _legacy_checked(info: ElementInfo) -> bool | None:
        legacy = get_pattern(info.element, uia.PatternId.LegacyIAccessiblePattern)
        if legacy is None:
            return None
        try:
            return bool(legacy.State & _STATE_SYSTEM_CHECKED)
        except COMError:
            return None

    def _do_select(self, target: Located, value: str | None = None, **_) -> str:
        info = target.info
        if value:
            return self._select_item(target, value)
        pattern = get_pattern(info.element, uia.PatternId.SelectionItemPattern)
        if pattern is not None:
            _checkpoint()
            pattern.Select(waitTime=0)
            _record()
            time.sleep(0.05)
            self._notify(self._container_hwnd(info))
            return f"Selected {label(info)} via SelectionItemPattern{self._verdict(bool(pattern.IsSelected))}"
        self.notes.append("no SelectionItemPattern, so it was clicked with the mouse")
        return self._mouse(target)

    def _find_items(self, container: Any, item: str) -> list[ElementInfo]:
        """在容器的后代里找名字为 item 的项（先完全同名，再包含），支持选择的排前面。"""
        ia = automation()
        for flags in (1, 3):  # 先忽略大小写的完全匹配，再子串匹配
            try:
                condition = ia.CreatePropertyConditionEx(uia.PropertyId.NameProperty, item, flags)
                found = find_all(container, condition)
            except COMError:
                found = []
            if found:
                found.sort(key=lambda m: "select" not in m.patterns)
                return found
        return []

    def _item_names(self, container: Any) -> list[str]:
        ia = automation()
        try:
            condition = ia.CreatePropertyCondition(
                uia.PropertyId.IsSelectionItemPatternAvailableProperty, True
            )
            return [m.name for m in find_all(container, condition) if m.name][:15]
        except COMError:
            return []

    def _select_item(self, target: Located, item: str) -> str:
        """在下拉框/列表/选项卡等容器里按名字选一项。"""
        info = target.info
        container = info.element
        # 可编辑的下拉框：直接写值最稳
        if (
            info.control_type == uia.ControlType.ComboBoxControl
            and "value" in info.patterns
            and not info.read_only
        ):
            pattern = get_pattern(container, uia.PatternId.ValuePattern)
            try:
                _checkpoint()
                pattern.SetValue(item, waitTime=0)
                _record()
                time.sleep(0.05)
                if self._read_back(info, item, exact=True):
                    self._notify(info.hwnd)
                    return f'Set {label(info)} to "{clip(item, 40)}" via ValuePattern (verified)'
            except COMError, AttributeError:
                pass
        expander = get_pattern(container, uia.PatternId.ExpandCollapsePattern)
        expanded_here = False
        if expander is not None:
            try:
                if expander.ExpandCollapseState == 0:
                    _checkpoint()
                    expander.Expand(waitTime=0)
                    _record()
                    expanded_here = True
                    time.sleep(0.25)
            except COMError:
                pass
        items = self._find_items(container, item)
        if not items:
            names = self._item_names(container)
            if expanded_here:
                expander.Collapse(waitTime=0)
            listed = ", ".join(f'"{clip(n, 30)}"' for n in names) or "none found"
            raise ActionError(f'No item named "{item}" inside {label(info)}. Items: {listed}.')
        chosen = items[0]
        if "scroll" in chosen.patterns:
            scroller = get_pattern(chosen.element, uia.PatternId.ScrollItemPattern)
            try:
                scroller.ScrollIntoView(waitTime=0)
            except COMError, AttributeError:
                pass
        if "select" in chosen.patterns:
            selector = get_pattern(chosen.element, uia.PatternId.SelectionItemPattern)
            _checkpoint()
            selector.Select(waitTime=0)
            _record()
            time.sleep(0.1)
            verified: bool | None = bool(selector.IsSelected)
            method = "SelectionItemPattern"
            self._notify(info.hwnd or self._container_hwnd(chosen))
        else:
            item_target = Located(info=chosen, window=target.window)
            x, y = self._point_or_fail(item_target)
            self.desktop.click(loc=[x, y], button="left", clicks=1)
            verified, method = None, "the mouse"
        if expanded_here:
            try:
                if expander.ExpandCollapseState == 1:
                    expander.Collapse(waitTime=0)
            except COMError:
                pass
        return f'Selected "{clip(chosen.name, 40)}" in {label(info)} via {method}{self._verdict(verified)}'

    def _expand_or_collapse(self, target: Located, expand: bool) -> str:
        info = target.info
        wanted = 1 if expand else 0
        verb = "Expanded" if expand else "Collapsed"
        pattern = get_pattern(info.element, uia.PatternId.ExpandCollapsePattern)
        if pattern is None:
            self.notes.append("no ExpandCollapsePattern, so it was clicked with the mouse")
            return self._mouse(target)
        before = pattern.ExpandCollapseState
        if before == wanted:
            return f"{label(info)} was already {_EXPAND_NAMES[wanted]}; nothing to do"
        _checkpoint()
        (pattern.Expand if expand else pattern.Collapse)(waitTime=0)
        _record()
        time.sleep(0.15)
        after = pattern.ExpandCollapseState
        if after == wanted:
            return f"{verb} {label(info)} via ExpandCollapsePattern (verified)"
        return f"{verb} {label(info)} via ExpandCollapsePattern, but it reports {_EXPAND_NAMES.get(after, after)}"

    def _do_expand(self, target: Located, **_) -> str:
        return self._expand_or_collapse(target, True)

    def _do_collapse(self, target: Located, **_) -> str:
        return self._expand_or_collapse(target, False)

    def _do_scroll_into_view(self, target: Located, **_) -> str:
        info = target.info
        pattern = get_pattern(info.element, uia.PatternId.ScrollItemPattern)
        if pattern is None:
            raise ActionError(
                f"{label(info)} does not support ScrollItemPattern; scroll its container with the Scroll tool instead."
            )
        _checkpoint()
        pattern.ScrollIntoView(waitTime=0)
        _record()
        time.sleep(0.1)
        info = self._fresh(target)
        where = (
            f"at ({info.center[0]},{info.center[1]})" if info.has_rect else "(no screen position)"
        )
        return f"Scrolled {label(info)} into view, now {where}" + (
            " but it is still offscreen" if info.offscreen else ""
        )

    def _do_get_value(self, target: Located, **_) -> str:
        if target.info.password:
            raise ActionError("Cannot read a password field.")
        info = self._fresh(target)
        # 密码框同样可能声明 TextPattern 或 LegacyIAccessible，不允许走后备读取。
        if info.password:
            raise ActionError("Cannot read a password field.")
        lines = [format_element(target.ref or None, info)]
        value = None
        if "value" in info.patterns:
            pattern = get_pattern(info.element, uia.PatternId.ValuePattern)
            try:
                value = pattern.Value if pattern is not None else None
            except COMError:
                value = None
        if value:
            lines.append(f"value: {_quote_block(value)}")
        elif "text" in info.patterns:
            text_pattern = get_pattern(info.element, uia.PatternId.TextPattern)
            try:
                text = text_pattern.DocumentRange.GetText(_GET_VALUE_LIMIT + 1)
            except COMError, AttributeError:
                text = ""
            if text:
                lines.append(f"text: {_quote_block(text)}")
        if len(lines) == 1:
            legacy = get_pattern(info.element, uia.PatternId.LegacyIAccessiblePattern)
            try:
                legacy_value = legacy.Value if legacy is not None else ""
            except COMError:
                legacy_value = ""
            lines.append(
                f"value: {_quote_block(legacy_value)}" if legacy_value else "value: (none)"
            )
        state = window_state_note(target.window.hwnd)
        if state:
            lines.append(f"Note: {state}.")
        return "\n".join(lines)


def _quote_block(text: str) -> str:
    """长文本截断到上限并注明，保留换行。"""
    text = str(text)
    if len(text) > _GET_VALUE_LIMIT:
        return f'"{text[:_GET_VALUE_LIMIT]}" (truncated to {_GET_VALUE_LIMIT} chars)'
    return f'"{text}"'
