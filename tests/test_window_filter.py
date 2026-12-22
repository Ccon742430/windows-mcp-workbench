"""窗口预筛（window_filter）：Snapshot 在任何 UIA 调用之前跳过哪些顶层窗口。"""

import os
from unittest.mock import MagicMock, patch

import pytest

from windows_mcp.desktop import window_filter
from windows_mcp.desktop.service import Desktop
from windows_mcp.tree.service import Tree
from windows_mcp.tree.views import BoundingBox
from windows_mcp.desktop.views import Size


OTHER_PID = os.getpid() + 1


def _owner(pid):
    """伪造 GetWindowThreadProcessId：返回 (线程号, 进程号)"""
    return lambda hwnd: (1, pid)


class TestIsWindowsMcpWindow:
    def test_window_of_this_process_is_ours(self, monkeypatch):
        monkeypatch.setattr(
            window_filter.win32process, "GetWindowThreadProcessId", _owner(os.getpid())
        )
        # 按进程判断，不看类名
        monkeypatch.setattr(window_filter.win32gui, "GetClassName", lambda hwnd: "Anything")

        assert window_filter.is_windows_mcp_window(100) is True

    @pytest.mark.parametrize(
        "class_name",
        [
            "WindowsMCPControl_0_top_24d8d5c2660",  # 另一个实例的“AI 控制中”边框
            "WindowsMCPControl_cursor_1f",  # 光标光晕
            "WindowsMCPFlash_24d8d0f3410",  # 截图闪光框
            "WindowsMCPControl12345",  # 输入监视线程的隐藏消息窗口
        ],
    )
    def test_other_instance_windows_match_by_class_prefix(self, monkeypatch, class_name):
        monkeypatch.setattr(
            window_filter.win32process, "GetWindowThreadProcessId", _owner(OTHER_PID)
        )
        monkeypatch.setattr(window_filter.win32gui, "GetClassName", lambda hwnd: class_name)

        assert window_filter.is_windows_mcp_window(100) is True

    @pytest.mark.parametrize("class_name", ["Chrome_WidgetWin_1", "Shell_TrayWnd", "MCPControl"])
    def test_other_process_windows_are_not_ours(self, monkeypatch, class_name):
        monkeypatch.setattr(
            window_filter.win32process, "GetWindowThreadProcessId", _owner(OTHER_PID)
        )
        monkeypatch.setattr(window_filter.win32gui, "GetClassName", lambda hwnd: class_name)

        assert window_filter.is_windows_mcp_window(100) is False

    def test_lookup_failure_means_not_ours(self, monkeypatch):
        def boom(hwnd):
            raise OSError("invalid window handle")

        monkeypatch.setattr(window_filter.win32process, "GetWindowThreadProcessId", boom)

        assert window_filter.is_windows_mcp_window(100) is False


class _FakeDwm:
    """伪造 DwmGetWindowAttribute：把 cloaked 值写进调用方传来的 DWORD"""

    def __init__(self, cloaked: int, result: int = 0):
        self.cloaked = cloaked
        self.result = result
        self.calls = []

    def DwmGetWindowAttribute(self, hwnd, attribute, value_ref, size):
        self.calls.append((hwnd, attribute))
        value_ref._obj.value = self.cloaked
        return self.result


class TestIsCloaked:
    @pytest.mark.parametrize("cloaked", [1, 2, 4])  # APP / SHELL / INHERITED
    def test_any_cloak_reason_counts(self, monkeypatch, cloaked):
        fake = _FakeDwm(cloaked)
        monkeypatch.setattr(window_filter, "_dwmapi", fake)

        assert window_filter.is_cloaked(100) is True
        assert fake.calls == [(100, 14)]  # DWMWA_CLOAKED

    def test_uncloaked_window(self, monkeypatch):
        monkeypatch.setattr(window_filter, "_dwmapi", _FakeDwm(0))

        assert window_filter.is_cloaked(100) is False

    def test_failed_query_means_not_cloaked(self, monkeypatch):
        monkeypatch.setattr(window_filter, "_dwmapi", _FakeDwm(1, result=-2147024809))

        assert window_filter.is_cloaked(100) is False

    def test_without_dwm_nothing_is_cloaked(self, monkeypatch):
        monkeypatch.setattr(window_filter, "_dwmapi", None)

        assert window_filter.is_cloaked(100) is False


class TestHasNoArea:
    def test_zero_size_window(self, monkeypatch):
        monkeypatch.setattr(window_filter.win32gui, "IsIconic", lambda hwnd: False)
        monkeypatch.setattr(window_filter.win32gui, "GetWindowRect", lambda hwnd: (0, 0, 0, 0))

        assert window_filter.has_no_area(100) is True

    def test_zero_width_window(self, monkeypatch):
        monkeypatch.setattr(window_filter.win32gui, "IsIconic", lambda hwnd: False)
        monkeypatch.setattr(window_filter.win32gui, "GetWindowRect", lambda hwnd: (5, 5, 5, 300))

        assert window_filter.has_no_area(100) is True

    def test_normal_window(self, monkeypatch):
        monkeypatch.setattr(window_filter.win32gui, "IsIconic", lambda hwnd: False)
        monkeypatch.setattr(window_filter.win32gui, "GetWindowRect", lambda hwnd: (0, 0, 1, 1))

        assert window_filter.has_no_area(100) is False

    def test_minimized_window_is_kept(self, monkeypatch):
        """最小化的应用窗口要留在“已打开窗口”列表里，哪怕矩形是空的"""
        monkeypatch.setattr(window_filter.win32gui, "IsIconic", lambda hwnd: True)
        monkeypatch.setattr(window_filter.win32gui, "GetWindowRect", lambda hwnd: (0, 0, 0, 0))

        assert window_filter.has_no_area(100) is False


class TestShouldSkipWindow:
    @pytest.fixture
    def visible_app_window(self, monkeypatch):
        """默认：别的进程的普通可见窗口，三项判断都不命中"""
        monkeypatch.setattr(window_filter, "is_windows_mcp_window", lambda hwnd: False)
        monkeypatch.setattr(window_filter, "is_cloaked", lambda hwnd: False)
        monkeypatch.setattr(window_filter, "has_no_area", lambda hwnd: False)

    def test_normal_window_is_kept(self, visible_app_window):
        assert window_filter.should_skip_window(100) is False

    @pytest.mark.parametrize("reason", ["is_windows_mcp_window", "is_cloaked", "has_no_area"])
    def test_each_reason_skips(self, visible_app_window, monkeypatch, reason):
        monkeypatch.setattr(window_filter, reason, lambda hwnd: True)

        assert window_filter.should_skip_window(100) is True

    def test_errors_keep_the_window(self, visible_app_window, monkeypatch):
        """预筛出错时宁可多遍历一个窗口，也不能把真窗口漏掉"""

        def boom(hwnd):
            raise OSError("window vanished")

        monkeypatch.setattr(window_filter, "is_cloaked", boom)

        assert window_filter.should_skip_window(100) is False


class TestGetControlsHandlesFiltering:
    @pytest.fixture
    def desktop(self):
        with patch.object(Desktop, "__init__", lambda self: None):
            return Desktop()

    def test_skipped_windows_never_reach_the_handle_set(self, desktop, monkeypatch):
        skipped = {200, 300}
        on_desktop_checks = []

        def fake_on_current_desktop(hwnd):
            on_desktop_checks.append(hwnd)
            return True

        monkeypatch.setattr(
            "windows_mcp.desktop.service.win32gui.EnumWindows",
            lambda callback, extra: [callback(hwnd, extra) for hwnd in (100, 200, 300, 400)],
        )
        monkeypatch.setattr("windows_mcp.desktop.service.win32gui.IsWindow", lambda hwnd: True)
        monkeypatch.setattr(
            "windows_mcp.desktop.service.win32gui.IsWindowVisible", lambda hwnd: True
        )
        monkeypatch.setattr("windows_mcp.desktop.service.win32gui.FindWindow", lambda *a: 0)
        monkeypatch.setattr(
            "windows_mcp.desktop.service.should_skip_window", lambda hwnd: hwnd in skipped
        )
        monkeypatch.setattr(
            "windows_mcp.desktop.service.is_window_on_current_desktop", fake_on_current_desktop
        )

        handles = desktop.get_controls_handles()

        assert handles == {100, 400}
        # 廉价的 Win32 预筛排在虚拟桌面 COM 查询前面：被跳过的窗口不再做 COM 调用
        assert on_desktop_checks == [100, 400]

    def test_shell_windows_are_still_added(self, desktop, monkeypatch):
        monkeypatch.setattr(
            "windows_mcp.desktop.service.win32gui.EnumWindows", lambda callback, extra: None
        )
        shell = {"Progman": 11, "Shell_TrayWnd": 22, "Shell_SecondaryTrayWnd": 0}
        monkeypatch.setattr(
            "windows_mcp.desktop.service.win32gui.FindWindow",
            lambda class_name, title: shell[class_name],
        )

        assert desktop.get_controls_handles() == {11, 22}


class TestTreeSkipsOwnWindows:
    @pytest.fixture
    def tree(self):
        mock_desktop = MagicMock()
        mock_desktop.get_screen_size.return_value = Size(width=1920, height=1080)
        mock_desktop.get_screen_box.return_value = BoundingBox(
            left=0, top=0, right=1920, bottom=1080, width=1920, height=1080
        )
        tree = Tree(mock_desktop)
        live_desktop = MagicMock()
        live_desktop.is_window_browser.return_value = False
        tree.desktop = live_desktop
        return tree

    def test_own_window_is_skipped_before_uia(self, tree, monkeypatch):
        own = {200}
        uia_attempts, traversed = [], []

        def fake_control_from_handle(handle):
            uia_attempts.append(handle)
            return MagicMock(ClassName="SomeWindow", Name="Some Window")

        def fake_get_nodes(self, handle, is_browser=False, wait_time=0, use_dom=False):
            traversed.append(handle)
            return ([], [], [], None)

        monkeypatch.delenv("WINDOWS_MCP_EXCLUDE_PROCESSES", raising=False)
        monkeypatch.setattr(
            "windows_mcp.tree.service.is_windows_mcp_window", lambda handle: handle in own
        )
        monkeypatch.setattr("windows_mcp.tree.service.ControlFromHandle", fake_control_from_handle)
        monkeypatch.setattr(Tree, "get_nodes", fake_get_nodes)

        _, _, _, failed, _ = tree.get_window_wise_nodes(
            windows_handles=[100, 200, 300], active_window_flag=True
        )

        assert uia_attempts == [100, 300]
        assert traversed == [100, 300]
        assert failed == []
