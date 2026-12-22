"""回归测试：默认策略下等待用户停手，允许独立的只读观察。

这里只测等待、观察和交还控制的策略。
"""

from __future__ import annotations

import asyncio
import time

import pytest
from fastmcp import Client, FastMCP

from windows_mcp.desktop.control import ControlBlocked, current_token
from windows_mcp.tools.control_notifications import (
    DEFAULT_HOOK_IDLE_SUSPEND,
    DEFAULT_USER_IDLE_WAIT,
    OBSERVATION_TOOLS,
    ControlNotifier,
    ControlToolGate,
    gate_options_from_env,
)


class FakeController:
    """与上游门控测试同款的假控制器：只模拟状态与租期调用记录"""

    def __init__(self):
        # 上游门控新读的两个属性（控制是否启用、门控策略）
        self.enabled = True
        self.policy = "relaxed"
        self.state = "ready"
        self.generation = 1
        self.wait_seconds = 0.0
        self.calls = []
        self.listeners = []

    def status(self):
        return {"state": self.state, "generation": self.generation, "wait_seconds": self.wait_seconds}

    def subscribe(self, callback):
        self.listeners.append(callback)

    def begin_call(self, name):
        if self.state not in ("ready", "ai"):
            raise ControlBlocked("USER_CONTROL", self.status())
        self.calls.append(("begin", name))
        self.state = "ai"
        return 7

    def end_call(self, token):
        self.calls.append(("end", token))

    def checkpoint(self, token):
        if self.state != "ai":
            raise ControlBlocked("CONTROL_PREEMPTED", self.status())


def make_server(controller, **gate_kwargs):
    mcp = FastMCP("test")
    mcp.add_middleware(ControlToolGate(controller, ControlNotifier(controller), **gate_kwargs))
    return mcp


# ---------------------------------------------------------------- 配置读取
def test_env_defaults_enable_local_behaviour():
    assert gate_options_from_env({}) == {
        "user_idle_wait": DEFAULT_USER_IDLE_WAIT,
        "observation_tools": OBSERVATION_TOOLS,
        "hook_idle_suspend": DEFAULT_HOOK_IDLE_SUSPEND,
    }


def test_env_zero_restores_upstream_behaviour():
    options = gate_options_from_env(
        {
            "WINDOWS_MCP_USER_IDLE_WAIT": "0",
            "WINDOWS_MCP_OBSERVE_DURING_USER_CONTROL": "0",
            "WINDOWS_MCP_HOOK_IDLE_SUSPEND": "0",
        }
    )
    assert options == {"user_idle_wait": 0.0, "observation_tools": (), "hook_idle_suspend": 0.0}


@pytest.mark.parametrize("raw", ["abc", "-3", "nan", "inf", ""])
def test_env_invalid_wait_falls_back_to_default(raw):
    assert gate_options_from_env({"WINDOWS_MCP_USER_IDLE_WAIT": raw})["user_idle_wait"] == (
        DEFAULT_USER_IDLE_WAIT
    )


def test_observation_set_contains_no_input_tool():
    # 只读名单里绝不能出现会注入鼠标键盘输入的工具
    assert OBSERVATION_TOOLS.isdisjoint(
        {"Click", "Type", "Move", "Scroll", "Shortcut", "MultiSelect", "MultiEdit", "App"}
    )


# ---------------------------------------------------------------- 只读工具
@pytest.mark.asyncio
async def test_observation_tool_runs_during_user_control_without_lease():
    controller = FakeController()
    mcp = make_server(controller, user_idle_wait=5, observation_tools=OBSERVATION_TOOLS)
    seen_tokens = []

    @mcp.tool(name="Screenshot")
    def screenshot():
        seen_tokens.append(current_token.get())
        return "pixels"

    async with Client(mcp) as client:
        controller.state = "user"
        started = time.monotonic()
        result = await client.call_tool("Screenshot")
        assert "pixels" in str(result.content)
        assert time.monotonic() - started < 1.0  # 不等待
    assert seen_tokens == [None]  # 没有申请 AI 控制租期
    assert controller.calls == []


@pytest.mark.asyncio
async def test_observation_tool_is_serialized_behind_running_action():
    controller = FakeController()
    mcp = make_server(controller, user_idle_wait=5, observation_tools=OBSERVATION_TOOLS)
    started, release = asyncio.Event(), asyncio.Event()
    order = []

    @mcp.tool(name="Hold")
    async def hold():
        started.set()
        await release.wait()
        order.append("hold")

    @mcp.tool(name="Snapshot")
    def snapshot():
        order.append("snapshot")
        return "tree"

    async with Client(mcp) as client:
        first = asyncio.create_task(client.call_tool("Hold"))
        await asyncio.wait_for(started.wait(), 10)
        second = asyncio.create_task(client.call_tool("Snapshot"))
        await asyncio.sleep(0.2)
        assert not second.done()  # 只读工具也要排在正在执行的操作后面，不能并发
        release.set()
        await first
        await second
    assert order == ["hold", "snapshot"]


# ---------------------------------------------------------------- 操作工具等用户停手
@pytest.mark.asyncio
async def test_action_waits_for_user_idle_then_runs():
    controller = FakeController()
    mcp = make_server(controller, user_idle_wait=5, observation_tools=OBSERVATION_TOOLS)

    @mcp.tool(name="Click")
    def click():
        return "clicked"

    async def user_stops_later():
        await asyncio.sleep(0.4)
        controller.state = "ready"

    async with Client(mcp) as client:
        controller.state = "user"
        helper = asyncio.create_task(user_stops_later())
        started = time.monotonic()
        result = await client.call_tool("Click")
        elapsed = time.monotonic() - started
        await helper
    assert "clicked" in str(result.content)
    assert 0.3 <= elapsed < 3.0
    assert controller.calls == [("begin", "Click"), ("end", 7)]


@pytest.mark.asyncio
async def test_action_gives_up_after_wait_budget():
    controller = FakeController()
    mcp = make_server(controller, user_idle_wait=0.5, observation_tools=OBSERVATION_TOOLS)

    @mcp.tool(name="Click")
    def click():
        return "clicked"

    async with Client(mcp) as client:
        controller.state = "user"
        started = time.monotonic()
        result = await client.call_tool("Click", raise_on_error=False)
        elapsed = time.monotonic() - started
    assert result.is_error
    assert "USER_CONTROL" in str(result.content)
    assert 0.4 <= elapsed < 3.0
    assert controller.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "wait_seconds", "code"),
    [("user", 9.0, "USER_CONTROL"), ("takeover_pending", 0.0, "TAKEOVER_PENDING")],
)
async def test_action_rejects_before_wait_when_control_cannot_be_returned(state, wait_seconds, code):
    controller = FakeController()
    mcp = make_server(controller, user_idle_wait=3)

    @mcp.tool(name="Click")
    def click():
        pytest.fail("争用控制权时不应执行动作")

    async with Client(mcp) as client:
        controller.state = state
        controller.wait_seconds = wait_seconds
        result = await asyncio.wait_for(
            client.call_tool("Click", raise_on_error=False), timeout=1.0
        )
    assert result.is_error and code in str(result.content)
    assert controller.calls == []


@pytest.mark.asyncio
async def test_unavailable_control_is_not_waited_for():
    controller = FakeController()
    mcp = make_server(controller, user_idle_wait=5, observation_tools=OBSERVATION_TOOLS)

    @mcp.tool(name="Click")
    def click():
        return "clicked"

    async with Client(mcp) as client:
        controller.state = "unavailable"
        started = time.monotonic()
        result = await client.call_tool("Click", raise_on_error=False)
    assert result.is_error
    assert "CONTROL_UNAVAILABLE" in str(result.content)
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_preempted_action_then_next_call_waits_for_user_idle():
    # 用户要求：被打断后也不直接报错，下一次调用同样先等用户停手再执行
    controller = FakeController()
    mcp = make_server(controller, user_idle_wait=5, observation_tools=OBSERVATION_TOOLS)

    @mcp.tool(name="Type")
    def type_tool():
        # 模拟：工具执行到一半，用户抢回了控制
        controller.state = "user"
        raise ControlBlocked("CONTROL_PREEMPTED", controller.status())

    @mcp.tool(name="Click")
    def click():
        return "clicked"

    async def user_stops_later():
        await asyncio.sleep(0.4)
        controller.state = "ready"

    async with Client(mcp) as client:
        interrupted = await client.call_tool("Type", raise_on_error=False)
        assert "CONTROL_PREEMPTED" in str(interrupted.content)

        helper = asyncio.create_task(user_stops_later())
        started = time.monotonic()
        assert "clicked" in str((await client.call_tool("Click")).content)
        assert time.monotonic() - started >= 0.3
        await helper


@pytest.mark.asyncio
async def test_uia_worker_sees_caller_control_token():
    # 门控设置的控制令牌必须跟着进入 UIA 专用线程，否则工具中途的抢回检查会失效
    import threading

    from windows_mcp.infrastructure.thread_affinity import run_uia_affine, uia_thread_id

    token = current_token.set(42)
    try:
        seen = await run_uia_affine(lambda: (threading.get_ident(), current_token.get()))
    finally:
        current_token.reset(token)
    assert seen == (uia_thread_id(), 42)


@pytest.mark.asyncio
async def test_default_construction_keeps_upstream_immediate_reject():
    controller = FakeController()
    mcp = make_server(controller)

    # 合并上游 #466 后：上游 relaxed 策略本身就放行 Screenshot 等只读工具，
    # “上游的立即拒绝”只剩操作类工具，所以这里改用 Click 验证
    @mcp.tool(name="Click")
    def click():
        return "clicked"

    async with Client(mcp) as client:
        controller.state = "user"
        started = time.monotonic()
        result = await client.call_tool("Click", raise_on_error=False)
    assert result.is_error and "USER_CONTROL" in str(result.content)
    assert time.monotonic() - started < 1.0
    # 报错带处理建议，让模型提醒用户松手，而不是空转 Wait 重试
    assert "AI_CONTROL_AVAILABLE" in str(result.content)
    assert "ControlStatus(timeout=12)" in str(result.content)
    assert "Do not poll" in str(result.content)
