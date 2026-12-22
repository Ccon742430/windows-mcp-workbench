import os
import sys

import pytest

# 使用合成画面。避免图形后端在模块导入期间初始化真实采集设备。
sys.modules["dxcam"] = None
os.environ["WINDOWS_MCP_DISABLE_FLASH"] = "1"
os.environ["FASTMCP_CHECK_FOR_UPDATES"] = "off"
os.environ["FASTMCP_TELEMETRY_MODE"] = "off"


@pytest.fixture(autouse=True)
def _no_desktop_effects(monkeypatch):
    """测试只使用模拟事件，漏掉替身时立即失败。"""
    import socket
    import win32gui
    from windows_mcp import uia
    from windows_mcp.desktop import control, service

    def refuse(*args, **kwargs):
        pytest.fail("Mock the operating system boundary before calling a desktop action.")

    # Windows 的 asyncio 用回环连接实现 socketpair，需要允许事件循环唤醒自身。
    connect = socket.socket.connect

    def local_only(sock, address):
        if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1"}:
            pytest.fail("Unexpected outbound connection during a unit test.")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.setattr(service, "_shell_execute", refuse)
    monkeypatch.setattr(service, "_apps_folder_in_process", refuse)
    monkeypatch.setattr(service.Desktop, "_get_apps_via_powershell", refuse)
    monkeypatch.setattr(service.Desktop, "_get_apps_from_shortcuts", refuse)
    for call in ("EnumWindows", "GetForegroundWindow", "SetForegroundWindow", "GetWindowText"):
        monkeypatch.setattr(win32gui, call, refuse)
    monkeypatch.setattr(control, "run_input_monitor", refuse)
    for module in (uia, uia.core):
        for name in ("SendInput", "mouse_event", "SetCursorPos", "Click", "SendKeys"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, refuse)


def pytest_report_header():
    import windows_mcp

    return f"Windows MCP Workbench source: {windows_mcp.__file__}"
