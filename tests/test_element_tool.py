"""Unit tests for the Find / Element tools and desktop/element_actions.py (all UIA calls faked)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

import windows_mcp.uia as uia
from windows_mcp.desktop import element_actions as A
from windows_mcp.desktop import element_locator as L
from windows_mcp.desktop.element_actions import ActionError, Covered, ElementActor, Located
from windows_mcp.desktop.element_locator import ElementInfo, ElementQuery, WindowTarget
from windows_mcp.tools import element as T

BUTTON = uia.ControlType.ButtonControl
EDIT = uia.ControlType.EditControl
PID = uia.PatternId


# ---------------------------------------------------------------- 假对象
class FakeDesktop:
    def __init__(self):
        self.calls = []

    def click(self, loc, button="left", clicks=1):
        self.calls.append(("click", tuple(loc), button, clicks))

    def type(self, loc, text, caret_position="idle", clear=False, press_enter=False):
        self.calls.append(("type", tuple(loc), text, caret_position, clear, press_enter))

    def bring_window_to_top(self, hwnd):
        self.calls.append(("front", hwnd))

    def shortcut(self, keys):
        self.calls.append(("shortcut", keys))


class FakeElement:
    def __init__(self, focused=False):
        self.CurrentHasKeyboardFocus = focused
        self.focus_calls = 0

    def SetFocus(self):
        self.focus_calls += 1


class InvokeStub:
    def __init__(self):
        self.invoked = 0

    def Invoke(self, waitTime=0):
        self.invoked += 1
        return True


class ValueStub:
    def __init__(self, value="", accepts=True):
        self.Value = value
        self.accepts = accepts
        self.set_calls = []
        self.IsReadOnly = False

    def SetValue(self, value, waitTime=0):
        self.set_calls.append(value)
        if self.accepts:
            self.Value = value
        return True


class ToggleStub:
    def __init__(self, state=0):
        self.ToggleState = state
        self.toggles = 0

    def Toggle(self, waitTime=0):
        self.toggles += 1
        self.ToggleState = 1 - self.ToggleState
        return True


class ExpandStub:
    def __init__(self, state=0):
        self.ExpandCollapseState = state

    def Expand(self, waitTime=0):
        self.ExpandCollapseState = 1
        return True

    def Collapse(self, waitTime=0):
        self.ExpandCollapseState = 0
        return True


def make_info(name="点我", control_type=BUTTON, patterns=(), **kwargs) -> ElementInfo:
    kwargs.setdefault("rect", (100, 100, 200, 140))
    kwargs.setdefault("hwnd", 11)
    return ElementInfo(
        element=kwargs.pop("element", FakeElement()),
        name=name,
        control_type=control_type,
        patterns=frozenset(patterns),
        **kwargs,
    )


@pytest.fixture
def actor_env(monkeypatch):
    """把执行器用到的窗口/UIA 函数都换成假的，返回 (desktop, patterns 表)。"""
    patterns: dict[int, object] = {}
    monkeypatch.setattr(A, "get_pattern", lambda element, pid: patterns.get(pid))
    monkeypatch.setattr(A, "refresh_info", lambda info: info)
    monkeypatch.setattr(A, "root_of", lambda hwnd: 1)
    monkeypatch.setattr(A, "notify_win32_change", lambda hwnd: None)
    monkeypatch.setattr(A.win32gui, "GetForegroundWindow", lambda: 1)
    monkeypatch.setattr(A.time, "sleep", lambda seconds: None)
    return FakeDesktop(), patterns


def located(info: ElementInfo) -> Located:
    return Located(info=info, window=WindowTarget(1, "甲测试窗 Alpha", "python.exe"), ref="e1")


# ---------------------------------------------------------------- 执行器
def test_invoke_uses_pattern_without_mouse(actor_env):
    desktop, patterns = actor_env
    patterns[PID.InvokePattern] = invoke = InvokeStub()
    message = ElementActor(desktop).run("invoke", located(make_info(patterns={"invoke"})))
    assert invoke.invoked == 1
    assert desktop.calls == []
    assert message.startswith('Invoked Button "点我" via InvokePattern.')


def test_invoke_without_pattern_falls_back_to_mouse(actor_env, monkeypatch):
    desktop, _ = actor_env
    monkeypatch.setattr(ElementActor, "_physical_point", lambda self, target: (150, 120))
    message = ElementActor(desktop).run("invoke", located(make_info()))
    assert desktop.calls == [("click", (150, 120), "left", 1)]
    assert "no InvokePattern" in message


def test_click_uses_real_mouse_at_checked_point(actor_env, monkeypatch):
    desktop, _ = actor_env
    monkeypatch.setattr(ElementActor, "_physical_point", lambda self, target: (150, 120))
    message = ElementActor(desktop).run("double_click", located(make_info()))
    assert desktop.calls == [("click", (150, 120), "left", 2)]
    assert message.startswith('Double-clicked Button "点我" at (150,120) with the mouse.')


def test_covered_click_falls_back_to_invoke(actor_env, monkeypatch):
    desktop, patterns = actor_env
    patterns[PID.InvokePattern] = invoke = InvokeStub()

    def covered(self, target):
        raise Covered('window "乙干扰窗 Bravo"')

    monkeypatch.setattr(ElementActor, "_physical_point", covered)
    message = ElementActor(desktop).run("click", located(make_info(patterns={"invoke"})))
    assert invoke.invoked == 1
    assert desktop.calls == []
    assert "covered by window" in message and "InvokePattern" in message


def test_covered_right_click_reports_blocker(actor_env, monkeypatch):
    desktop, _ = actor_env

    def covered(self, target):
        raise Covered('window "乙干扰窗 Bravo"')

    monkeypatch.setattr(ElementActor, "_physical_point", covered)
    with pytest.raises(
        ActionError, match='Cannot right-click Button "点我": it is covered by window'
    ):
        ElementActor(desktop).run("right_click", located(make_info(patterns={"invoke"})))


def test_set_value_via_pattern_is_verified(actor_env):
    desktop, patterns = actor_env
    patterns[PID.ValuePattern] = value = ValueStub()
    info = make_info("", EDIT, patterns={"value"}, class_name="Edit")
    message = ElementActor(desktop).run("set_value", located(info), value="你好\n世界")
    assert value.set_calls == ["你好\r\n世界"]  # Win32 Edit 需要 \r\n
    assert desktop.calls == []
    assert "via ValuePattern" in message and "(verified)" in message


def test_set_value_falls_back_to_keyboard_when_read_back_differs(actor_env, monkeypatch):
    desktop, patterns = actor_env
    patterns[PID.ValuePattern] = ValueStub(value="旧", accepts=False)
    monkeypatch.setattr(ElementActor, "_physical_point", lambda self, target: (150, 120))
    info = make_info("", EDIT, patterns={"value"})
    message = ElementActor(desktop).run("set_value", located(info), value="新")
    assert ("type", (150, 120), "新", "idle", True, False) in desktop.calls
    assert "via keyboard" in message
    assert 'ValuePattern read back "旧"' in message


def test_set_value_without_pattern_types_and_presses_enter(actor_env, monkeypatch):
    desktop, _ = actor_env
    monkeypatch.setattr(ElementActor, "_physical_point", lambda self, target: (150, 120))
    info = make_info("", EDIT, element=FakeElement(focused=True))
    message = ElementActor(desktop).run("set_value", located(info), value="abc", press_enter=True)
    assert desktop.calls[0] == ("type", (150, 120), "abc", "idle", True, False)
    assert desktop.calls[-1] == ("shortcut", "Enter")
    assert "pressed Enter" in message


def test_type_appends_by_default_and_verifies_substring(actor_env, monkeypatch):
    desktop, patterns = actor_env
    patterns[PID.ValuePattern] = ValueStub(value="hello world")
    monkeypatch.setattr(ElementActor, "_physical_point", lambda self, target: (150, 120))
    info = make_info("", EDIT, patterns={"value"})
    message = ElementActor(desktop).run("type", located(info), value="world")
    assert desktop.calls == [("type", (150, 120), "world", "end", False, False)]
    assert "Typed into" in message and "(verified)" in message


def test_type_reports_cover_as_action_error(actor_env, monkeypatch):
    desktop, _ = actor_env

    def covered(self, target):
        raise Covered('Pane "popup"')

    monkeypatch.setattr(ElementActor, "_physical_point", covered)
    with pytest.raises(ActionError, match='covered by Pane "popup"'):
        ElementActor(desktop).run("type", located(make_info("", EDIT)), value="x")


def test_clear_via_pattern(actor_env):
    desktop, patterns = actor_env
    patterns[PID.ValuePattern] = value = ValueStub(value="abc")
    message = ElementActor(desktop).run("clear", located(make_info("", EDIT, patterns={"value"})))
    assert value.Value == ""
    assert "Cleared" in message and "(verified)" in message


def test_toggle_to_requested_state(actor_env):
    desktop, patterns = actor_env
    patterns[PID.TogglePattern] = toggle = ToggleStub(state=0)
    info = make_info("记住我", uia.ControlType.CheckBoxControl, patterns={"toggle"})
    message = ElementActor(desktop).run("toggle", located(info), value="on")
    assert toggle.ToggleState == 1 and toggle.toggles == 1
    assert "is now checked" in message
    message = ElementActor(desktop).run("toggle", located(info), value="on")
    assert toggle.toggles == 1
    assert "already checked" in message


def test_toggle_rejects_bad_value(actor_env):
    desktop, patterns = actor_env
    patterns[PID.TogglePattern] = ToggleStub()
    with pytest.raises(ActionError, match="'on' or 'off'"):
        ElementActor(desktop).run("toggle", located(make_info(patterns={"toggle"})), value="maybe")


def test_expand_is_idempotent(actor_env):
    desktop, patterns = actor_env
    patterns[PID.ExpandCollapsePattern] = expander = ExpandStub(state=0)
    info = make_info("文件", uia.ControlType.MenuItemControl, patterns={"expand"})
    assert "Expanded" in ElementActor(desktop).run("expand", located(info))
    assert expander.ExpandCollapseState == 1
    assert "already expanded" in ElementActor(desktop).run("expand", located(info))
    assert "Collapsed" in ElementActor(desktop).run("collapse", located(info))


def test_select_item_by_name_in_container(actor_env, monkeypatch):
    desktop, patterns = actor_env
    patterns[PID.ExpandCollapsePattern] = expander = ExpandStub(state=0)

    class SelectStub:
        IsSelected = False

        def Select(self, waitTime=0):
            self.IsSelected = True
            return True

    selector = SelectStub()
    item = make_info("选项二", uia.ControlType.ListItemControl, patterns={"select"})
    original_get_pattern = A.get_pattern

    def get_pattern(element, pid):
        if element is item.element and pid == PID.SelectionItemPattern:
            return selector
        return patterns.get(pid)

    monkeypatch.setattr(A, "get_pattern", get_pattern)
    monkeypatch.setattr(ElementActor, "_find_items", lambda self, container, name: [item])
    combo = make_info("城市", uia.ControlType.ComboBoxControl, patterns={"expand"})
    message = ElementActor(desktop).run("select", located(combo), value="选项二")
    assert selector.IsSelected
    assert expander.ExpandCollapseState == 0  # 选完收起
    assert 'Selected "选项二" in ComboBox "城市" via SelectionItemPattern (verified)' in message
    assert original_get_pattern is not get_pattern


def test_select_item_missing_lists_available(actor_env, monkeypatch):
    desktop, _ = actor_env
    monkeypatch.setattr(ElementActor, "_find_items", lambda self, container, name: [])
    monkeypatch.setattr(ElementActor, "_item_names", lambda self, container: ["北京", "上海"])
    combo = make_info("城市", uia.ControlType.ComboBoxControl)
    with pytest.raises(ActionError, match='No item named "广州".*"北京", "上海"'):
        ElementActor(desktop).run("select", located(combo), value="广州")


@pytest.mark.parametrize("refreshed", [True, False])
def test_get_value_never_reads_password_patterns(actor_env, monkeypatch, refreshed):
    desktop, _ = actor_env
    info = make_info("Field", EDIT, patterns={"value", "text"}, password=not refreshed)
    if refreshed:
        monkeypatch.setattr(A, "refresh_info", lambda _: make_info(password=True))
    monkeypatch.setattr(A, "get_pattern", lambda *_: pytest.fail("密码框不能请求后备模式"))
    with pytest.raises(ActionError, match="password field"):
        ElementActor(desktop).run("get_value", located(info))


@pytest.mark.parametrize("action", ["type", "set_value"])
def test_password_entry_does_not_echo_input(actor_env, monkeypatch, action):
    desktop, patterns = actor_env
    patterns[PID.ValuePattern] = ValueStub()
    monkeypatch.setattr(ElementActor, "_point_or_fail", lambda *args: (50, 50))
    target = located(make_info("Field", EDIT, patterns={"value"}, password=True))
    result = ElementActor(desktop).run(action, target, value="sample-input")
    assert "[redacted]" in result and "sample-input" not in result


def test_get_value_reads_value_pattern(actor_env):
    desktop, patterns = actor_env
    patterns[PID.ValuePattern] = ValueStub(value="第一行\n第二行")
    message = ElementActor(desktop).run(
        "get_value", located(make_info("", EDIT, patterns={"value"}))
    )
    assert message.splitlines()[0].startswith('[e1] Edit ""')
    assert 'value: "第一行\n第二行"' in message


def test_focus_falls_back_to_click(actor_env, monkeypatch):
    desktop, _ = actor_env
    monkeypatch.setattr(ElementActor, "_physical_point", lambda self, target: (150, 120))
    element = FakeElement(focused=False)
    message = ElementActor(desktop).run("focus", located(make_info(element=element)))
    assert element.focus_calls == 1
    assert desktop.calls == [("click", (150, 120), "left", 1)]
    assert "SetFocus did not take effect" in message


def test_observe_reports_disappearance_and_new_foreground(actor_env, monkeypatch):
    desktop, patterns = actor_env
    patterns[PID.InvokePattern] = InvokeStub()
    windows = iter([1, 99])
    monkeypatch.setattr(A.win32gui, "GetForegroundWindow", lambda: next(windows))
    monkeypatch.setattr(A, "root_of", lambda hwnd: hwnd)
    monkeypatch.setattr(A.win32gui, "GetWindowText", lambda hwnd: "另存为")
    monkeypatch.setattr(A, "refresh_info", lambda info: None)
    message = ElementActor(desktop).run("invoke", located(make_info(patterns={"invoke"}, hwnd=1)))
    assert "the element is gone" in message
    assert 'foreground window is now "另存为"' in message


class FakeWin32:
    """notify_win32_change 用到的 win32gui 函数的假实现。"""

    def __init__(self, cls, style=0, cursel=0):
        self.cls, self.style, self.cursel = cls, style, cursel
        self.sent = []

    def install(self, monkeypatch):
        monkeypatch.setattr(A.win32gui, "IsWindow", lambda hwnd: True)
        monkeypatch.setattr(A.win32gui, "GetClassName", lambda hwnd: self.cls)
        monkeypatch.setattr(A.win32gui, "GetWindowLong", lambda hwnd, index: self.style)
        monkeypatch.setattr(
            A.win32gui, "SendMessage", lambda hwnd, msg, wparam, lparam: self.cursel
        )
        monkeypatch.setattr(A.win32gui, "GetParent", lambda hwnd: 500)
        monkeypatch.setattr(A.win32gui, "GetDlgCtrlID", lambda hwnd: 202)
        monkeypatch.setattr(
            A.win32gui, "SendMessageTimeout", lambda *args: self.sent.append(args) or (1, 0)
        )
        return self


def test_notify_win32_combo_selection(monkeypatch):
    fake = FakeWin32("ComboBox", cursel=1).install(monkeypatch)
    assert A.notify_win32_change(77) == "CBN_SELCHANGE"
    parent, msg, wparam, lparam = fake.sent[0][:4]
    assert (parent, msg, wparam, lparam) == (500, A.win32con.WM_COMMAND, (1 << 16) | 202, 77)


def test_notify_win32_editable_combo_without_selection(monkeypatch):
    FakeWin32("ComboBox", cursel=-1).install(monkeypatch)
    assert A.notify_win32_change(77) == "CBN_EDITCHANGE"


def test_notify_win32_listbox_needs_lbs_notify(monkeypatch):
    fake = FakeWin32("ListBox", style=0).install(monkeypatch)
    assert A.notify_win32_change(77) is None and fake.sent == []
    fake.style = 0x0001
    assert A.notify_win32_change(77) == "LBN_SELCHANGE"


def test_notify_win32_edit_only_multiline(monkeypatch):
    fake = FakeWin32("Edit", style=0).install(monkeypatch)
    assert A.notify_win32_change(77) is None  # 单行编辑框系统自己会通知
    fake.style = 0x0004
    assert A.notify_win32_change(77) == "EN_CHANGE"


def test_notify_win32_ignores_other_classes(monkeypatch):
    FakeWin32("Chrome_WidgetWin_1").install(monkeypatch)
    assert A.notify_win32_change(77) is None
    assert A.notify_win32_change(0) is None


def test_set_value_notifies_win32_parent(actor_env, monkeypatch):
    desktop, patterns = actor_env
    patterns[PID.ValuePattern] = ValueStub()
    notified = []
    monkeypatch.setattr(A, "notify_win32_change", lambda hwnd: notified.append(hwnd) or "EN_CHANGE")
    info = make_info("", EDIT, patterns={"value"}, hwnd=77)
    message = ElementActor(desktop).run("set_value", located(info), value="x")
    assert notified == [77]
    assert "sent EN_CHANGE so the app notices the change" in message


def test_adapt_newlines_only_for_win32_edits():
    assert A.adapt_newlines("a\nb\r\nc", make_info(class_name="Edit")) == "a\r\nb\r\nc"
    assert A.adapt_newlines("a\nb", make_info(class_name="RichEdit20W")) == "a\r\nb"
    assert A.adapt_newlines("a\nb", make_info(class_name="Chrome_WidgetWin_1")) == "a\nb"


# ---------------------------------------------------------------- 点击点与遮挡判断
def test_clickable_point_skips_covered_center(monkeypatch):
    actor = ElementActor(FakeDesktop())
    monkeypatch.setattr(A.uia, "GetVirtualScreenRect", lambda: (0, 0, 1920, 1080))
    blocked = {(150, 120)}
    monkeypatch.setattr(
        ElementActor,
        "_blocker_at",
        lambda self, x, y, info, root: 'Pane "tip"' if (x, y) in blocked else None,
    )
    point, blocker = actor._clickable_point(make_info(), (100, 100, 200, 140), 1)
    assert point == (150, 110) and blocker is None


def test_clickable_point_reports_first_blocker(monkeypatch):
    actor = ElementActor(FakeDesktop())
    monkeypatch.setattr(A.uia, "GetVirtualScreenRect", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(ElementActor, "_blocker_at", lambda self, x, y, info, root: 'window "乙"')
    assert actor._clickable_point(make_info(), (100, 100, 200, 140), 1) == (None, 'window "乙"')
    assert actor._clickable_point(make_info(), (0, 0, 0, 0), 1)[0] is None


# ---------------------------------------------------------------- 工具层
@pytest.fixture
def clean_cache(monkeypatch):
    # 引用编号是单调递增的（旧引用永远不会指向别的控件），每个测试用一个全新的缓存
    cache = L.ElementCache()
    monkeypatch.setattr(T, "element_cache", cache)
    monkeypatch.setattr(L, "element_cache", cache)
    return cache


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"action": "explode", "name": "x"}, "action must be one of"),
        ({"action": "click"}, "Identify the element"),
        ({"action": "set_value", "name": "x"}, "set_value needs value"),
        ({"action": "type", "name": "x"}, "type needs value"),
        ({"action": "click", "name": "x", "clear": True}, "clear=true only applies"),
        ({"action": "click", "name": "x", "press_enter": "true"}, "press_enter=true only applies"),
        ({"action": "click", "name": "x", "timeout": 99}, "timeout must be between"),
        ({"action": "click", "name": "x", "index": "two"}, "index must be an integer"),
        ({"action": "click", "name": "x", "exact": "yes"}, "exact"),
    ],
)
def test_run_element_validates_arguments(kwargs, message):
    with pytest.raises(ValueError, match=message):
        T.run_element(FakeDesktop(), **kwargs)


def test_run_element_unknown_ref(clean_cache):
    with pytest.raises(ValueError, match="Unknown ref 'e42'"):
        T.run_element(FakeDesktop(), "click", ref="e42")


def test_run_element_locates_acts_and_returns_ref(monkeypatch, clean_cache):
    target_info = make_info(patterns={"invoke"})
    result = L.LocateResult(WindowTarget(1, "甲测试窗 Alpha", "python.exe"), [target_info], 0.05, 1)
    seen = {}

    def fake_locate(window, query, timeout, until=None):
        seen["until"] = until([target_info])
        seen["query"] = query
        return result

    monkeypatch.setattr(T, "locate", fake_locate)
    monkeypatch.setattr(
        T.ElementActor, "run", lambda self, action, target, **kw: f"{action} {target.info.name}."
    )
    output = T.run_element(
        FakeDesktop(), "invoke", window="甲", name="点我", index="1", timeout="2"
    )
    assert seen["until"] is True
    assert seen["query"] == ElementQuery(name="点我")
    assert output.splitlines()[0] == "invoke 点我."
    assert output.splitlines()[1].startswith('ref=e1 in window "甲测试窗 Alpha"')
    assert clean_cache.get("e1").info is target_info


def test_run_element_waits_for_enabled_then_reports_disabled(monkeypatch, clean_cache):
    disabled = make_info(enabled=False)
    result = L.LocateResult(WindowTarget(1, "w"), [disabled], 1.0, 5)
    monkeypatch.setattr(
        T,
        "locate",
        lambda window, query, timeout, until=None: result if not until([disabled]) else None,
    )
    with pytest.raises(ActionError, match="is disabled"):
        T.run_element(FakeDesktop(), "click", name="点我", timeout=1)


def test_run_element_not_found_message(monkeypatch, clean_cache):
    empty = L.LocateResult(WindowTarget(1, "w"), [], 1.0, 5)
    monkeypatch.setattr(T, "locate", lambda *a, **k: empty)
    monkeypatch.setattr(
        T, "not_found_message", lambda result, query, timeout: "No element matching x"
    )
    with pytest.raises(LookupError, match="No element matching x"):
        T.run_element(FakeDesktop(), "click", name="x", timeout=1)


def test_run_element_by_ref_relocates_stale_element(monkeypatch, clean_cache):
    old = make_info(runtime_id=(1,))
    new = make_info(runtime_id=(2,))
    ref = clean_cache.add(
        L.CachedElement(old, WindowTarget(1, "w"), "w", ElementQuery(name="点我"), 0)
    )
    monkeypatch.setattr(T, "refresh_info", lambda info: None)
    monkeypatch.setattr(T, "relocate", lambda entry, timeout: new)
    captured = {}

    def fake_run(self, action, target, **kw):
        captured["target"] = target
        return "done."

    monkeypatch.setattr(T.ElementActor, "run", fake_run)
    output = T.run_element(FakeDesktop(), "invoke", ref=ref.upper())
    assert captured["target"].info is new
    assert "re-created" in captured["target"].note
    assert output.splitlines()[1].startswith(f"ref={ref}")


@pytest.mark.parametrize("replacement", [None, "另一条记录"])
def test_strict_ref_never_substitutes_a_stale_or_recycled_control(monkeypatch, clean_cache, replacement):
    old = make_info("目标记录", runtime_id=(1,))
    new = None if replacement is None else make_info(replacement, runtime_id=(1,))
    ref = clean_cache.add(
        L.CachedElement(old, WindowTarget(1, "w"), "w", ElementQuery(control_type="Button"), 0)
    )
    monkeypatch.setattr(T, "refresh_info", lambda info: new)
    monkeypatch.setattr(T, "relocate", lambda *args: pytest.fail("严格引用不能按位置重新定位"))
    monkeypatch.setattr(T.ElementActor, "run", lambda *args, **kw: pytest.fail("不应操作替换控件"))
    with pytest.raises(LookupError, match="Find this target again"):
        T.run_element(FakeDesktop(), "invoke", ref=ref, strict_ref=True)


def test_strict_ref_rejects_a_different_window_before_touching_the_control(monkeypatch, clean_cache):
    target = make_info("目标记录", runtime_id=(1,))
    ref = clean_cache.add(
        L.CachedElement(target, WindowTarget(1, "w"), 1, ElementQuery(control_type="Button"), 0)
    )
    monkeypatch.setattr(T, "refresh_info", lambda *args: pytest.fail("窗口不匹配时不应访问控件"))
    with pytest.raises(LookupError, match="different window"):
        T.run_element(FakeDesktop(), "invoke", ref=ref, window=2, strict_ref=True)


def test_strict_ref_keeps_original_identity_after_ordinary_reference_was_relocated(monkeypatch, clean_cache):
    old = make_info("原记录", runtime_id=(1,))
    replacement = make_info("其他记录", runtime_id=(2,))
    ref = clean_cache.add(
        L.CachedElement(old, WindowTarget(1, "w"), 1, ElementQuery(control_type="Button"), 0)
    )
    seen = []
    monkeypatch.setattr(T, "refresh_info", lambda info: None if info is old else info)
    monkeypatch.setattr(T, "relocate", lambda *args: replacement)
    monkeypatch.setattr(T.ElementActor, "run", lambda self, action, target, **kw: seen.append(target.info) or "done")
    T.run_element(FakeDesktop(), "invoke", ref=ref)
    with pytest.raises(LookupError, match="original control"):
        T.run_element(FakeDesktop(), "invoke", ref=ref, strict_ref=True)
    assert seen == [replacement]


def test_run_find_compact_reuses_refs_without_reading_values_or_overlap(monkeypatch, clean_cache):
    info = make_info("点我", EDIT, patterns={"value"}, runtime_id=(1,))
    result = L.LocateResult(WindowTarget(1, "w"), [info, make_info("隐藏的结果")], 0.04, 1)
    monkeypatch.setattr(T, "locate", lambda *a, **k: result)
    monkeypatch.setattr(T, "element_value", lambda *a: pytest.fail("不应读取控件值"))
    monkeypatch.setattr(T, "covering_window", lambda *a: pytest.fail("不应逐项判断遮挡"))
    data = T.run_find(limit=1)
    assert data == {"window": 1, "total": 2, "truncated": True, "items": [
        {"ref": "e1", "name": "点我", "name_truncated": False, "type": "Edit",
         "automation_id": "", "states": [], "actions": ["set_value"]},
    ]}
    assert clean_cache.get("e1").info is info


def test_element_batch_skips_only_generic_after_state_observation(monkeypatch):
    info = make_info("目标记录", runtime_id=(1,))
    target = Located(info=info, window=WindowTarget(1, "w"))
    ran = []
    monkeypatch.setattr(A.win32gui, "GetForegroundWindow", lambda: pytest.fail("批内不读前台"))
    monkeypatch.setattr(ElementActor, "_observe", lambda *args: pytest.fail("批内不逐项观察"))
    monkeypatch.setattr(
        ElementActor, "_do_invoke", lambda self, target, **kw: ran.append(target.info.name) or "Invoked"
    )
    with A.after_state.quiet():
        assert ElementActor(FakeDesktop()).run("invoke", target) == "Invoked."
    assert ran == ["目标记录"]


def test_run_find_lists_results_with_refs(monkeypatch, clean_cache):
    infos = [
        make_info("点我", automation_id="102", patterns={"invoke"}),
        make_info("", EDIT, patterns={"value"}, rect=(0, 0, 50, 20)),
        make_info("关闭"),
    ]
    result = L.LocateResult(WindowTarget(1, "甲测试窗 Alpha", "python.exe"), infos, 0.04, 1)
    monkeypatch.setattr(T, "locate", lambda *a, **k: result)
    monkeypatch.setattr(T, "window_state_note", lambda hwnd: "")
    monkeypatch.setattr(T, "element_value", lambda info, limit: "你好")
    monkeypatch.setattr(T, "covering_window", lambda x, y, root: "乙" if x == 150 else None)
    monkeypatch.setattr(T, "root_of", lambda hwnd: hwnd)
    output = T.run_find(window="甲", limit=2, compact=False)
    lines = output.splitlines()
    assert lines[0].startswith(
        'Window "甲测试窗 Alpha" (hwnd 1, python.exe): 3 matches for (visible interactive controls)'
    )
    assert lines[1] == '[e1] Button "点我" at (150,120) id=102 [covered by "乙"] actions=invoke'
    assert lines[2] == '[e2] Edit "" at (25,10) value="你好" actions=set_value'
    assert lines[3].startswith("... 1 more not shown")
    assert clean_cache.get("e2").position == 1


def test_run_find_validates_limit_and_reports_not_found(monkeypatch):
    with pytest.raises(ValueError, match="limit"):
        T.run_find(name="x", limit=0)
    empty = L.LocateResult(WindowTarget(1, "w"), [], 0.5, 3)
    monkeypatch.setattr(T, "locate", lambda *a, **k: empty)
    monkeypatch.setattr(
        T, "not_found_message", lambda result, query, timeout: "No element matching y"
    )
    with pytest.raises(LookupError, match="No element matching y"):
        T.run_find(name="y", timeout=0.5)


class FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Callable] = {}

    def tool(self, *, name: str, **kwargs: object) -> Callable:
        def decorator(func: Callable) -> Callable:
            self.tools[name] = func
            return func

        return decorator


def test_register_adds_find_and_element():
    mcp = FakeMCP()
    T.register(mcp, get_desktop=lambda: None, get_analytics=lambda: None)
    assert set(mcp.tools) == {"Find", "Element"}
