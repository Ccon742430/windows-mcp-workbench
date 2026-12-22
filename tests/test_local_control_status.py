"""走实际 MCP 注册和控制器，只模拟输入状态，不安装钩子或操作桌面。"""

import asyncio
import time

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from windows_mcp.desktop.control import ControlCoordinator
from windows_mcp.tools import control_status
from windows_mcp.tools.control_notifications import ControlNotifier, ControlToolGate


@pytest.fixture
def server(monkeypatch):
    owner = ControlCoordinator()
    owner._state = "user"
    owner._last_user = time.monotonic()
    monkeypatch.setattr(control_status, "get_controller", lambda: owner)
    mcp = FastMCP("status-test")
    gate = ControlToolGate(owner, ControlNotifier(owner))
    mcp.add_middleware(gate)
    control_status.register(mcp, get_desktop=None, get_analytics=None)
    return mcp, owner, gate


async def test_snapshot_is_immediate_and_wait_is_opt_in(server):
    mcp, owner, _ = server
    async with Client(mcp) as client:
        tool = (await client.list_tools())[0]
        param = tool.input_schema["properties"]["timeout"]
        assert param["default"] == param["minimum"] == 0
        assert param["maximum"] == 30
        reply = await asyncio.wait_for(client.call_tool("ControlStatus"), 1)
        assert reply.data["state"] == "user" and reply.data["wait_seconds"] > 0
        assert "ControlStatus(timeout=12)" in reply.data["hint"]
        for timeout in (-1, 31):
            bad = await client.call_tool(
                "ControlStatus", {"timeout": timeout}, raise_on_error=False
            )
            assert bad.is_error
    assert not owner._listeners


@pytest.mark.parametrize("state", ["ready", "ai", "takeover_pending", "disabled", "unavailable"])
async def test_only_waits_for_user(server, state):
    mcp, owner, _ = server
    owner.enabled = state != "disabled"
    owner._state = state
    owner._lease_until = time.monotonic() + 30
    async with Client(mcp) as client:
        reply = await asyncio.wait_for(client.call_tool("ControlStatus", {"timeout": 12}), 1)
    assert reply.data["state"] == state
    assert not owner._listeners and not owner._active_calls


async def test_one_request_wakes_on_release_without_claiming_or_blocking(server):
    mcp, owner, gate = server
    # 即使冷却时间归零，按键尚未松开也不能交出控制权。
    owner._last_user -= 20
    owner._pressed.add(1)
    async with Client(mcp) as client:
        waiting = asyncio.create_task(client.call_tool("ControlStatus", {"timeout": 12}))
        async with asyncio.timeout(1):
            while not owner._listeners and not waiting.done():
                await asyncio.sleep(0.01)
        assert not waiting.done() and not gate._call_lock.locked()
        now = await asyncio.wait_for(client.call_tool("ControlStatus"), 1)
        assert now.data["state"] == "user" and now.data["wait_seconds"] == 0
        owner._pressed.clear()
        await asyncio.to_thread(owner._handle, ("tick",))
        result = await asyncio.wait_for(waiting, 1)
    assert result.data["state"] == "ready"
    assert result.data["timed_out"] is False
    assert not owner._listeners and not owner._active_calls and not owner._suppress


async def test_input_resets_idle_but_never_extends_wait_budget(server):
    mcp, owner, _ = server
    owner.idle_timeout_seconds = 0.2
    async with Client(mcp) as client:
        owner._handle(("key",))
        started = time.monotonic()
        waiting = asyncio.create_task(client.call_tool("ControlStatus", {"timeout": 0.35}))
        async with asyncio.timeout(1.5):
            while not waiting.done():
                await asyncio.sleep(0.05)
                owner._handle(("key",))
        reply = await waiting
    assert 0.3 <= time.monotonic() - started < 1.5
    assert reply.data["state"] == "user" and reply.data["timed_out"]
    assert "do not poll" in reply.data["hint"].lower()
    assert not owner._listeners and not owner._active_calls


async def test_cancel_removes_only_the_waiters_subscription(server):
    _, owner, _ = server

    def other(status):
        pass

    owner.subscribe(other)
    waiting = asyncio.create_task(control_status._wait_for_idle(owner, 12))
    await asyncio.sleep(0)
    assert len(owner._listeners) == 2
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert owner._listeners == [other]


async def test_slow_control_lock_never_holds_the_event_loop_or_extends_timeout(server):
    _, owner, _ = server
    # 模拟另一线程持有控制锁，给测试留一个兜底释放时间，防止回归时卡死。
    import threading

    owner._lock.acquire()
    release = threading.Timer(1.5, owner._lock.release)
    release.start()
    try:
        started = time.monotonic()
        with pytest.raises(ToolError, match="unavailable at timeout"):
            await control_status._wait_for_idle(owner, 0.05)
        assert time.monotonic() - started < 1
        assert not owner._listeners
    finally:
        release.cancel()
        release.join()
        if owner._lock.locked():
            owner._lock.release()
