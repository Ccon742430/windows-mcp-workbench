"""Unit tests for desktop/element_locator.py (no real UI Automation calls)."""

from __future__ import annotations

import pytest
from _ctypes import COMError

import windows_mcp.uia as uia
from windows_mcp.desktop import element_locator as L
from windows_mcp.desktop.element_locator import (
    AmbiguousMatch,
    CachedElement,
    ElementCache,
    ElementInfo,
    ElementQuery,
    TopWindow,
    WindowTarget,
)

P = uia.PropertyId
BUTTON = uia.ControlType.ButtonControl
TEXT = uia.ControlType.TextControl
EDIT = uia.ControlType.EditControl


def info(name="OK", control_type=BUTTON, **kwargs) -> ElementInfo:
    kwargs.setdefault("rect", (0, 0, 100, 40))
    kwargs.setdefault("element", object())
    return ElementInfo(name=name, control_type=control_type, **kwargs)


# ---------------------------------------------------------------- 控件类型
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Button", BUTTON),
        ("button", BUTTON),
        ("ButtonControl", BUTTON),
        ("list item", uia.ControlType.ListItemControl),
        ("textbox", EDIT),
        ("link", uia.ControlType.HyperlinkControl),
        ("checkbox", uia.ControlType.CheckBoxControl),
    ],
)
def test_resolve_control_type_accepts_names_and_aliases(text, expected):
    assert L.resolve_control_type(text) == expected


def test_resolve_control_type_localized_name_returns_none():
    assert L.resolve_control_type("按钮") is None


def test_resolve_control_type_unknown_english_name_lists_valid_types():
    with pytest.raises(ValueError, match="Unknown control_type 'Foo'.*Button"):
        L.resolve_control_type("Foo")


def test_type_name_is_short_english():
    assert L.type_name(BUTTON) == "Button"
    assert L.type_name(123456) == "Unknown"


# ---------------------------------------------------------------- 窗口匹配
WINDOWS = [
    TopWindow(hwnd=1, title="记事本 - a.txt", pid=10),
    TopWindow(hwnd=2, title="画板", pid=20),
    TopWindow(hwnd=3, title="画板帮助 - Chrome", pid=30),
    TopWindow(hwnd=4, title="", pid=20),
    TopWindow(hwnd=5, title="Untitled - Notepad", pid=40),
]
NAMES = {10: "notepad.exe", 20: "Canvas.exe", 30: "chrome.exe", 40: "notepad.exe"}


def test_match_window_prefers_exact_title():
    window, count = L.match_window("画板", WINDOWS, foreground=3, name_of_pid=NAMES.get)
    assert (window.hwnd, count) == (2, 1)


def test_match_window_substring_prefers_foreground_then_z_order():
    window, count = L.match_window("notepad", WINDOWS, foreground=0, name_of_pid=NAMES.get)
    assert (window.hwnd, count) == (5, 1)  # title substring wins over process name
    window, count = L.match_window("记事本", WINDOWS, foreground=1, name_of_pid=NAMES.get)
    assert window.hwnd == 1
    window, count = L.match_window(
        "a", [WINDOWS[0], WINDOWS[4]], foreground=5, name_of_pid=NAMES.get
    )
    assert (window.hwnd, count) == (5, 2)


def test_match_window_by_process_name_prefers_titled_windows():
    window, count = L.match_window("canvas.exe", WINDOWS, foreground=0, name_of_pid=NAMES.get)
    assert window.hwnd == 2
    window, _ = L.match_window("CANVAS", WINDOWS, foreground=0, name_of_pid=NAMES.get)
    assert window.hwnd == 2


def test_match_window_no_match():
    assert L.match_window("播放器", WINDOWS, foreground=0, name_of_pid=NAMES.get) == (None, 0)


def test_resolve_window_by_handle(monkeypatch):
    monkeypatch.setattr(L.win32gui, "IsWindow", lambda hwnd: hwnd == 0x1234)
    monkeypatch.setattr(L.win32gui, "GetWindowText", lambda hwnd: "目标")
    monkeypatch.setattr(L, "_pid_name", lambda hwnd: "app.exe")
    assert L.resolve_window(0x1234).title == "目标"
    assert L.resolve_window("0x1234").hwnd == 0x1234
    assert L.resolve_window(" 4660 ").hwnd == 0x1234
    with pytest.raises(LookupError, match="does not exist"):
        L.resolve_window(99)


def test_resolve_window_default_is_foreground(monkeypatch):
    monkeypatch.setattr(L.win32gui, "GetForegroundWindow", lambda: 77)
    monkeypatch.setattr(L.win32gui, "GetWindowText", lambda hwnd: "前台")
    monkeypatch.setattr(L, "_pid_name", lambda hwnd: "x.exe")
    target = L.resolve_window(None)
    assert (target.hwnd, target.title, target.process) == (77, "前台", "x.exe")


def test_resolve_window_unknown_title_lists_open_windows(monkeypatch):
    monkeypatch.setattr(L, "list_top_windows", lambda: WINDOWS)
    monkeypatch.setattr(L.win32gui, "GetForegroundWindow", lambda: 0)
    monkeypatch.setattr(L, "process_name", lambda pid: NAMES.get(pid, ""))
    with pytest.raises(LookupError, match='No window matches.*"画板"'):
        L.resolve_window("不存在")


def test_resolve_window_rejects_bool():
    with pytest.raises(ValueError):
        L.resolve_window(True)


# ---------------------------------------------------------------- 查询条件
class FakeAutomation:
    def __init__(self, ex_fails=False):
        self.calls = []
        self.ex_fails = ex_fails

    def CreatePropertyCondition(self, pid, value):
        self.calls.append(("prop", pid, value))
        return ("prop", pid, value)

    def CreatePropertyConditionEx(self, pid, value, flags):
        if self.ex_fails and pid == P.NameProperty:
            raise COMError(-2147024809, "E_INVALIDARG", None)
        self.calls.append(("propex", pid, value, flags))
        return ("propex", pid, value, flags)

    def CreateAndCondition(self, a, b):
        return ("and", a, b)

    def CreateOrCondition(self, a, b):
        return ("or", a, b)

    def CreateTrueCondition(self):
        return ("true",)


def test_build_condition_name_substring_and_type():
    ia = FakeAutomation()
    condition, post_filter = L.build_condition(ElementQuery(name="保存", control_type="Button"), ia)
    assert not post_filter
    assert ("propex", P.NameProperty, "保存", 3) in ia.calls
    assert ("prop", P.ControlTypeProperty, BUTTON) in ia.calls
    assert condition[0] == "and"


def test_build_condition_exact_name_and_localized_type():
    ia = FakeAutomation()
    L.build_condition(
        ElementQuery(name="确定", exact=True, control_type="按钮", class_name="Button"), ia
    )
    assert ("propex", P.NameProperty, "确定", 1) in ia.calls
    assert ("propex", P.LocalizedControlTypeProperty, "按钮", 1) in ia.calls
    assert ("propex", P.ClassNameProperty, "Button", 1) in ia.calls


def test_build_condition_empty_query_lists_visible_interactive_controls():
    ia = FakeAutomation()
    L.build_condition(ElementQuery(), ia)
    types = {call[2] for call in ia.calls if call[1] == P.ControlTypeProperty}
    assert types == set(L.INTERACTIVE_TYPES)
    assert ("prop", P.IsOffscreenProperty, False) in ia.calls


def test_build_condition_falls_back_to_python_name_filter():
    ia = FakeAutomation(ex_fails=True)
    _, post_filter = L.build_condition(ElementQuery(name="abc", automation_id="7"), ia)
    assert post_filter
    assert L.name_matches("xABCx", ElementQuery(name="abc"))
    assert not L.name_matches("xABCx", ElementQuery(name="abc", exact=True))


def test_query_describe_and_empty_name_semantics():
    assert ElementQuery(name="").is_empty()
    assert not ElementQuery(name="", exact=True).is_empty()
    assert (
        ElementQuery(name="确定", control_type="Button").describe()
        == 'name~"确定" control_type=Button'
    )
    assert ElementQuery(name="确定", exact=True).describe() == 'name="确定"'
    assert ElementQuery().describe() == "(visible interactive controls)"


# ---------------------------------------------------------------- 读缓存属性
class CachedElementStub:
    def __init__(self, values):
        self.values = values

    def GetCachedPropertyValue(self, pid):
        return self.values.get(pid)


def test_read_info_converts_cached_values():
    element = CachedElementStub(
        {
            P.NameProperty: "记住我",
            P.ControlTypeProperty: uia.ControlType.CheckBoxControl,
            P.AutomationIdProperty: "remember",
            P.BoundingRectangleProperty: (10.0, 20.0, 100.0, 30.0),
            P.IsEnabledProperty: True,
            P.IsOffscreenProperty: False,
            P.RuntimeIdProperty: (42, 7),
            P.IsTogglePatternAvailableProperty: True,
            P.ToggleToggleStateProperty: 1,
            P.SelectionItemIsSelectedProperty: True,  # 不支持 SelectionItem 时不能当真
            P.ValueIsReadOnlyProperty: True,
        }
    )
    result = L.read_info(element)
    assert result.rect == (10, 20, 110, 50)
    assert result.center == (60, 35)
    assert result.runtime_id == (42, 7)
    assert result.patterns == {"toggle"}
    assert result.toggle_state == 1
    assert result.selected is None
    assert result.read_only is False
    assert result.flags() == ["checked"]
    assert result.capabilities() == ["toggle"]


def test_read_info_handles_missing_rect():
    result = L.read_info(CachedElementStub({P.ControlTypeProperty: TEXT}))
    assert not result.has_rect
    assert result.name == ""


# ---------------------------------------------------------------- 选择
def test_choose_element_by_index():
    matches = [info("a"), info("b"), info("c")]
    assert L.choose_element(matches, ElementQuery(name="x"), index=2)[0].name == "b"
    assert L.choose_element(matches, ElementQuery(name="x"), index=-1)[0].name == "c"
    with pytest.raises(IndexError, match="3 element"):
        L.choose_element(matches, ElementQuery(name="x"), index=4)
    with pytest.raises(IndexError):
        L.choose_element(matches, ElementQuery(name="x"), index=0)


def test_choose_element_prefers_exact_name():
    matches = [info("确定并关闭"), info("确定")]
    picked, note = L.choose_element(matches, ElementQuery(name="确定"), action="click")
    assert picked.name == "确定"
    assert "exact-name" in note


def test_choose_element_prefers_control_supporting_the_action_pattern():
    matches = [info("搜索", patterns=frozenset()), info("搜索", patterns=frozenset({"invoke"}))]
    picked, note = L.choose_element(matches, ElementQuery(name="搜索"), action="invoke")
    assert picked is matches[1]
    assert "invoke-capable" in note


def test_choose_element_prefers_interactive_over_label():
    matches = [info("设置", control_type=TEXT), info("设置", control_type=BUTTON)]
    picked, _ = L.choose_element(matches, ElementQuery(name="设置"), action="click")
    assert picked is matches[1]


def test_choose_element_prefers_visible_enabled():
    matches = [info("OK", enabled=False), info("OK", offscreen=True), info("OK")]
    picked, _ = L.choose_element(matches, ElementQuery(control_type="Button"), action="click")
    assert picked is matches[2]


def test_choose_element_ambiguous_lists_original_positions():
    matches = [info("上一行", enabled=False), info("最小化"), info("关闭")]
    with pytest.raises(AmbiguousMatch) as exc:
        L.choose_element(matches, ElementQuery(control_type="Button"), action="click")
    message = str(exc.value)
    assert "3 elements match" in message
    assert '[2] Button "最小化"' in message and '[3] Button "关闭"' in message
    assert "上一行" not in message
    assert "index=N" in message


# ---------------------------------------------------------------- 显示
def test_format_element_line():
    line = L.format_element(
        "e3",
        info(
            "点我",
            automation_id="102",
            rect=(99, 481, 219, 517),
            patterns=frozenset({"invoke"}),
            enabled=False,
        ),
        covered_by="乙",
    )
    assert (
        line == '[e3] Button "点我" at (159,499) id=102 [disabled, covered by "乙"] actions=invoke'
    )


def test_format_element_value_and_no_rect():
    line = L.format_element(
        None,
        info("", control_type=EDIT, rect=(0, 0, 0, 0), patterns=frozenset({"value"})),
        value="你好\n世界",
    )
    assert line == 'Edit "" (no screen position) value="你好 世界" actions=set_value'


def test_clip():
    assert L.clip("a\nb   c", 10) == "a b c"
    assert L.clip("x" * 20, 5) == "xxxx…"


# ---------------------------------------------------------------- 引用缓存
def _entry(name="OK"):
    return CachedElement(info(name), WindowTarget(1, "w"), "w", ElementQuery(name=name), 0)


def test_element_cache_refs_and_eviction():
    cache = ElementCache(capacity=2)
    first = cache.add(_entry("a"))
    second = cache.add(_entry("b"))
    third = cache.add(_entry("c"))
    assert (first, second, third) == ("e1", "e2", "e3")
    assert cache.get("e1") is None
    assert cache.get(" E3 ").info.name == "c"


def test_relocate_prefers_runtime_id_then_position(monkeypatch):
    old = info("OK", runtime_id=(42, 1))
    entry = CachedElement(old, WindowTarget(5, "w"), "w", ElementQuery(name="OK"), 1)
    monkeypatch.setattr(L.win32gui, "IsWindow", lambda hwnd: True)
    same = info("OK", runtime_id=(42, 1))
    other = info("OK", runtime_id=(42, 2))
    result = L.LocateResult(WindowTarget(5, "w"), [other, same], 0.0, 1)
    monkeypatch.setattr(L, "locate", lambda *a, **k: result)
    assert L.relocate(entry, 0) is same

    entry.info = info("OK", runtime_id=(42, 9))
    assert L.relocate(entry, 0) is same  # 位置 1 上同名同类型

    entry.info = info("Cancel", runtime_id=(42, 9))
    assert L.relocate(entry, 0) is None


def test_relocate_never_jumps_to_another_foreground_window(monkeypatch):
    entry = CachedElement(info("OK"), WindowTarget(5, "w"), None, ElementQuery(name="OK"), 0)
    monkeypatch.setattr(L.win32gui, "IsWindow", lambda hwnd: False)
    monkeypatch.setattr(L, "locate", lambda *a, **k: pytest.fail("must not search the new foreground window"))
    assert L.relocate(entry, 0) is None


# ---------------------------------------------------------------- 查找 + 等待
def test_locate_waits_until_the_element_appears(monkeypatch):
    rounds = iter([[], [], [info("OK")]])
    monkeypatch.setattr(L, "build_condition", lambda query: ("cond", False))
    monkeypatch.setattr(L, "resolve_window", lambda spec: WindowTarget(5, "w"))
    monkeypatch.setattr(
        L, "automation", lambda: type("IA", (), {"ElementFromHandle": lambda self, h: "root"})()
    )
    monkeypatch.setattr(L, "find_all", lambda root, cond: next(rounds))
    monkeypatch.setattr(L, "POLL_GAP", 0.001)
    result = L.locate("w", ElementQuery(name="OK"), timeout=5)
    assert [m.name for m in result.matches] == ["OK"]
    assert result.attempts == 3


def test_locate_times_out_with_empty_result(monkeypatch):
    monkeypatch.setattr(L, "build_condition", lambda query: ("cond", False))
    monkeypatch.setattr(L, "resolve_window", lambda spec: WindowTarget(5, "w"))
    monkeypatch.setattr(
        L, "automation", lambda: type("IA", (), {"ElementFromHandle": lambda self, h: "root"})()
    )
    monkeypatch.setattr(L, "find_all", lambda root, cond: [])
    monkeypatch.setattr(L, "POLL_GAP", 0.001)
    result = L.locate("w", ElementQuery(name="OK"), timeout=0.05)
    assert result.matches == []
    assert result.attempts >= 2


def test_locate_raises_when_window_never_appears(monkeypatch):
    def missing(spec):
        raise LookupError("No window matches 'x'")

    monkeypatch.setattr(L, "build_condition", lambda query: ("cond", False))
    monkeypatch.setattr(L, "resolve_window", missing)
    monkeypatch.setattr(L, "POLL_GAP", 0.001)
    with pytest.raises(LookupError, match="No window matches"):
        L.locate("x", ElementQuery(name="OK"), timeout=0.02)


def test_locate_python_name_filter_and_until(monkeypatch):
    monkeypatch.setattr(L, "build_condition", lambda query: ("cond", True))
    monkeypatch.setattr(L, "resolve_window", lambda spec: WindowTarget(5, "w"))
    monkeypatch.setattr(
        L, "automation", lambda: type("IA", (), {"ElementFromHandle": lambda self, h: "root"})()
    )
    monkeypatch.setattr(L, "find_all", lambda root, cond: [info("Save"), info("Cancel")])
    result = L.locate("w", ElementQuery(name="sav"), timeout=0, until=lambda found: True)
    assert [m.name for m in result.matches] == ["Save"]


def test_not_found_message_lists_visible_controls(monkeypatch):
    monkeypatch.setattr(L, "window_state_note", lambda hwnd: "window is minimized")
    monkeypatch.setattr(
        L, "automation", lambda: type("IA", (), {"ElementFromHandle": lambda self, h: "root"})()
    )
    monkeypatch.setattr(L, "build_condition", lambda query: ("cond", False))
    monkeypatch.setattr(
        L, "find_all", lambda root, cond: [info("保存"), info("", control_type=EDIT)]
    )
    result = L.LocateResult(WindowTarget(5, "记事本"), [], 3.0, 10)
    message = L.not_found_message(result, ElementQuery(name="另存"), 3)
    assert 'No element matching name~"另存"' in message
    assert "after 3s" in message
    assert "window is minimized" in message
    assert 'Button "保存"' in message
