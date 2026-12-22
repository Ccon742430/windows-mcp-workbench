"""回归测试：已打开窗口优先（ListWindows、App switch 找标签页、App launch 复用已开窗口）。"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from windows_mcp.desktop import app_windows, service
from windows_mcp.desktop.app_windows import AppWindow, Tab, find_target, format_windows, running_windows
from windows_mcp.desktop.service import Desktop
from windows_mcp.desktop.views import Status


def window(handle, name, process, status=Status.NORMAL, **kwargs):
    return AppWindow(handle=handle, name=name, process=process, pid=handle, status=status, **kwargs)


EDGE_PROJECT = window(1, "项目中心控制台 - 用户1 - Microsoft Edge", "msedge.exe", window_aumid="MSEdge")
EDGE_NEW = window(2, "新选项卡 - 用户1 - Microsoft Edge", "msedge.exe", window_aumid="MSEdge")
NOTEPAD = window(
    3,
    "笔记.txt - 记事本",
    "Notepad.exe",
    Status.MINIMIZED,
    process_aumid="Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
)
CANVAS = window(4, "画板", "Canvas.exe", Status.MINIMIZED)
CHROME_ARTICLE = window(5, "How to use Notepad - Google Chrome", "chrome.exe", window_aumid="Chrome")
WINDOWS = [EDGE_PROJECT, EDGE_NEW, NOTEPAD, CANVAS, CHROME_ARTICLE]

TABS = {
    1: [Tab("项目中心控制台", True), Tab("项目管理 - 演示平台", False)],
    2: [Tab("新选项卡", True)],
    5: [Tab("How to use Notepad", True)],
}


def tabs_of(w):
    return TABS.get(w.handle, [])


# ---------------------------------------------------------------- 按名字找（App switch）
@pytest.mark.parametrize(
    "query, handle, tab",
    [
        ("画板", 4, None),  # 标题相等
        ("项目中心", 1, None),  # 标题包含
        ("Microsoft Edge", 1, None),  # 多个命中取 Z 序最前
        ("msedge", 1, None),  # 程序名
        ("notepad.exe", 3, None),
        ("演示平台", 1, "项目管理 - 演示平台"),  # 只在后台标签页里
        ("4", 4, None),  # 句柄
    ],
)
def test_find_target_tiers(query, handle, tab):
    hit = find_target(query, WINDOWS, tabs_of)
    assert hit is not None and hit.handle == handle
    assert (hit.tab.name if hit.tab else None) == tab


def test_find_target_prefers_title_and_reports_none():
    assert find_target("How to use", WINDOWS, tabs_of).handle == 5
    assert find_target("完全不存在的窗口", WINDOWS, tabs_of) is None
    assert find_target("", WINDOWS, tabs_of) is None


def test_edge_title_with_zero_width_space_is_normalized():
    raw = window(9, "x - 用户1 - Microsoft\u200b Edge", "msedge.exe")
    assert find_target("microsoft edge", [raw]) is raw


# ---------------------------------------------------------------- 是否已在运行（App launch）
def test_running_windows_matches_aumid_exe_and_title_suffix():
    assert running_windows(WINDOWS, "microsoft edge", "MSEdge") == [EDGE_PROJECT, EDGE_NEW]
    assert running_windows(WINDOWS, "记事本", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App") == [NOTEPAD]
    assert running_windows(WINDOWS, "画板", r"C:\Demo\Canvas.exe") == [CANVAS]
    # 没有 AppID 时按标题：等于显示名或以 " - 显示名" 结尾
    assert running_windows(WINDOWS, "记事本", "") == [NOTEPAD]


def test_running_windows_ignores_pages_that_merely_mention_the_app():
    # Chrome 里一篇讲 Notepad 的网页不能算“记事本已开着”
    assert running_windows([CHROME_ARTICLE], "notepad", "") == []
    assert running_windows(WINDOWS, "google chrome", "Chrome") == [CHROME_ARTICLE]


def test_running_windows_compares_full_exe_path_and_skips_generic_hosts():
    # 只比文件名会把 C:\Alpha\app.exe 的窗口当成 C:\Beta\app.exe 已开着
    alpha = window(11, "Alpha", "app.exe", exe_path=r"C:\Alpha\app.exe")
    assert running_windows([alpha], "beta", r"C:\Beta\app.exe") == []
    assert running_windows([alpha], "alpha", r"C:\Alpha\APP.exe") == [alpha]
    # pythonw.exe 跑着别的 GUI，不能算“IDLE 已开着”
    other_gui = window(12, "Some Tool", "pythonw.exe", exe_path=r"C:\Python\pythonw.exe")
    assert running_windows([other_gui], "idle", r"C:\Python\pythonw.exe") == []


def test_identity_conflict_blocks_title_fallback():
    # 路径/AppID 明确不同的窗口不能靠标题兜底被当成“已开着”
    other = window(13, "note - Beta", "other.exe", exe_path=r"C:\Other\other.exe")
    assert running_windows([other], "beta", r"C:\Beta\app.exe") == []
    edge_note = window(14, "草稿 - 记事本", "msedge.exe", window_aumid="MSEdge")
    assert running_windows([edge_note], "记事本", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App") == []


def test_inbox_alias_beats_fuzzy_match_to_notepad_plus_plus(monkeypatch):
    notepad_id = "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"
    monkeypatch.setattr(
        service, "_apps_folder_in_process", lambda: {"记事本": notepad_id, "notepad++": r"C:\npp\notepad++.exe"}
    )
    d = Desktop.__new__(Desktop)
    monkeypatch.setattr(d, "_get_apps_from_shortcuts", lambda: {"uninstall notepad++": r"C:\npp\uninstall.lnk"})
    apps = d.get_apps_from_start_menu()
    assert "uninstall notepad++" not in apps
    assert d._match_start_app("Notepad", allow_slow=False) == ("notepad", notepad_id)
    assert d._match_start_app("Notepad++", allow_slow=False) == ("notepad++", r"C:\npp\notepad++.exe")


def test_numeric_name_falls_back_to_title_when_no_such_handle():
    report = window(21, "2026 年报.pdf - Acrobat", "Acrobat.exe")
    assert find_target("2026", [report]) is report
    assert find_target("21", [report]) is report


def test_running_windows_accepts_profile_specific_aumid():
    profile = window(7, "x - Google Chrome", "chrome.exe", window_aumid="Chrome.ProfileA")
    assert running_windows([profile], "google chrome", "Chrome") == [profile]


# ---------------------------------------------------------------- 列表输出
def test_format_windows_marks_foreground_state_and_tabs():
    front = window(1, "项目中心控制台 - 用户1 - Microsoft Edge", "msedge.exe", Status.MAXIMIZED, foreground=True)
    lines = format_windows([front, CANVAS], {1: TABS[1]}).splitlines()
    assert lines[1] == "* 项目中心控制台 - 用户1 - Microsoft Edge — msedge.exe [maximized] (handle 1)"
    assert lines[2] == "    tabs (2, * = shown): [项目中心控制台]* [项目管理 - 演示平台]"
    assert lines[3] == "  画板 — Canvas.exe [minimized] (handle 4)"
    assert format_windows([]) == "No application windows are open."


# ---------------------------------------------------------------- Desktop 接线
@pytest.fixture
def desktop(monkeypatch):
    d = Desktop.__new__(Desktop)
    monkeypatch.setattr(service, "_apps_folder_in_process", lambda: {})
    monkeypatch.setattr(d, "_get_apps_from_shortcuts", lambda: {})
    monkeypatch.setattr(d, "_get_apps_via_powershell", lambda: {})
    monkeypatch.setattr(app_windows, "list_app_windows", lambda: list(WINDOWS))
    monkeypatch.setattr(app_windows, "browser_tabs", lambda handle: TABS.get(handle, []))
    d._activate_window = Mock(side_effect=lambda w: (f"Switched to {w.name} window.", 0))
    d._apps_cache = (
        service.perf_counter(),
        {
            "microsoft edge": "MSEdge",
            "记事本": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
            "计算器": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
        },
    )
    launched = []
    monkeypatch.setattr(service, "_shell_execute", lambda target: launched.append(target) or 0)
    monkeypatch.setattr(d, "_wait_for_new_window", lambda *a, **k: True)
    monkeypatch.setattr(Desktop, "_visible_top_level_windows", staticmethod(lambda: {}))
    d.launched = launched
    return d


def test_launch_switches_to_running_instance_instead_of_starting_another(desktop):
    result = desktop.app("launch", "Microsoft Edge")
    assert "was already open, so no new instance was started" in result
    assert "Other open windows of it" in result
    desktop._activate_window.assert_called_once_with(EDGE_PROJECT)
    assert desktop.launched == []


def test_launch_starts_program_that_is_not_running(desktop):
    assert desktop.app("launch", "计算器") == "计算器 launched."
    assert desktop.launched == ["shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"]
    desktop._activate_window.assert_not_called()


def test_new_window_forces_a_second_instance(desktop):
    assert desktop.app("launch", "记事本", new_window=True) == "记事本 launched."
    assert desktop.launched == ["shell:AppsFolder\\Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"]


def test_switch_selects_background_browser_tab(desktop, monkeypatch):
    selected = []
    monkeypatch.setattr(app_windows, "select_tab", lambda tab: selected.append(tab.name) or True)
    response, status = desktop.switch_app("演示平台")
    assert status == 0
    assert response.endswith('Switched to its tab "项目管理 - 演示平台".')
    assert selected == ["项目管理 - 演示平台"]


def test_switch_fails_when_tab_cannot_be_selected(desktop, monkeypatch):
    # 标签页没选中却报成功，Batch 会接着往错误的标签页里输入
    monkeypatch.setattr(app_windows, "select_tab", lambda tab: False)
    response, status = desktop.switch_app("演示平台")
    assert status == 1
    assert "Could not select its tab" in response
    with pytest.raises(ValueError, match="Could not select its tab"):
        desktop.app("switch", "演示平台")


def test_switch_passes_user_takeover_through(desktop):
    from windows_mcp.desktop.control import ControlBlocked

    desktop._activate_window.side_effect = ControlBlocked("CONTROL_PREEMPTED", {"state": "user"})
    with pytest.raises(ControlBlocked):
        desktop.switch_app("画板")


def test_launch_failures_raise_instead_of_returning_text(desktop, monkeypatch):
    desktop._activate_window.side_effect = lambda w: ("Failed to bring it to the foreground.", 1)
    with pytest.raises(ValueError, match="could not be brought to the front"):
        desktop.app("launch", "Microsoft Edge")
    monkeypatch.setattr(desktop, "_get_apps_via_powershell", lambda: {})
    with pytest.raises(ValueError, match="not found in start menu"):
        desktop.app("launch", "完全不存在的程序 xyz")


def test_missing_name_merges_powershell_aliases_once(desktop, monkeypatch):
    calls = []

    def aliases():
        calls.append(1)
        return {"notepad": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"}

    monkeypatch.setattr(desktop, "_get_apps_via_powershell", aliases)
    assert desktop._match_start_app("Notepad") == ("notepad", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App")
    assert desktop._match_start_app("Notepad") is not None
    assert calls == [1]  # 别名只补查一次


def test_switch_reports_open_windows_when_nothing_matches(desktop):
    response, status = desktop.switch_app("完全不存在的窗口")
    assert status == 1
    assert "No open window or browser tab matches" in response
    assert '"画板" (Canvas.exe)' in response
    desktop._activate_window.assert_not_called()
