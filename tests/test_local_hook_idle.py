"""回归测试：空闲卸掉全局鼠标键盘钩子，下一次工具调用前装回。

背景：每个会话各起一个 windows-mcp，每个实例的低级钩子都会串行拖慢每一次鼠标移动。
配置项 WINDOWS_MCP_HOOK_IDLE_SUSPEND（秒，0 = 钩子常驻的上游行为）。
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from fastmcp import Client, FastMCP

from windows_mcp.desktop import control
from windows_mcp.desktop.control import ControlBlocked
from windows_mcp.tools import control_notifications
from windows_mcp.tools.control_notifications import (
    DEFAULT_HOOK_IDLE_SUSPEND,
    ControlNotifier,
    ControlToolGate,
    gate_options_from_env,
)


class FakeController:
    """假控制器：记录钩子装卸与租期调用；卸载后状态为 unavailable，装回后为 ready"""

    def __init__(self):
        # 上游门控新读的两个属性（控制是否启用、门控策略）
        self.enabled = True
        self.policy = "relaxed"
        self.state = "ready"
        self.generation = 1
        self.events = []
        self.listeners = []
        self.resume_error: Exception | None = None
        self.suspend_delay = 0.0
        self.resume_delay = 0.0

    def status(self):
        return {"state": self.state, "generation": self.generation, "wait_seconds": 0.0}

    def subscribe(self, callback):
        self.listeners.append(callback)

    def begin_call(self, name):
        if self.state not in ("ready", "ai"):
            raise ControlBlocked("CONTROL_UNAVAILABLE", self.status())
        self.events.append(("begin", name))
        self.state = "ai"
        return 7

    def end_call(self, token):
        self.events.append(("end", token))
        self.state = "ready"

    def checkpoint(self, token):
        if self.state != "ai":
            raise ControlBlocked("CONTROL_PREEMPTED", self.status())

    def suspend_idle(self):
        time.sleep(self.suspend_delay)
        self.events.append("suspend")
        self.state = "unavailable"
        return True

    def resume_idle(self):
        time.sleep(self.resume_delay)
        if self.resume_error:
            raise self.resume_error
        self.events.append("resume")
        self.state = "ready"


@pytest.fixture(autouse=True)
def no_resume_settle(monkeypatch):
    monkeypatch.setattr(control_notifications, "HOOK_RESUME_SETTLE", 0.0)


def make_server(controller, idle):
    gate = ControlToolGate(controller, ControlNotifier(controller), hook_idle_suspend=idle)
    mcp = FastMCP("test")
    mcp.add_middleware(gate)

    @mcp.tool(name="Click")
    def click():
        controller.events.append("click")
        return "clicked"

    return mcp, gate


# ---------------------------------------------------------------- 配置读取
def test_env_default_suspends_after_five_minutes():
    assert gate_options_from_env({})["hook_idle_suspend"] == DEFAULT_HOOK_IDLE_SUSPEND == 300.0


@pytest.mark.parametrize(
    "raw, expected",
    [("0", 0.0), ("60", 60.0), ("abc", 300.0), ("-1", 300.0), ("nan", 300.0), ("", 300.0)],
)
def test_env_parsing(raw, expected):
    options = gate_options_from_env({"WINDOWS_MCP_HOOK_IDLE_SUSPEND": raw})
    assert options["hook_idle_suspend"] == expected


# ---------------------------------------------------------------- 门控
@pytest.mark.asyncio
async def test_idle_gate_suspends_then_next_call_resumes_before_running():
    controller = FakeController()
    mcp, gate = make_server(controller, idle=0.2)
    watcher = asyncio.create_task(gate.watch_idle())
    try:
        async with Client(mcp) as client:
            await asyncio.sleep(0.6)
            assert controller.events == ["suspend"]  # 只卸一次
            result = await client.call_tool("Click")
            assert "clicked" in str(result.content)
    finally:
        await gate.stop_idle_watch(watcher)
    # 先装回钩子，再申请租期、执行工具
    assert controller.events[:5] == ["suspend", "resume", ("begin", "Click"), "click", ("end", 7)]


@pytest.mark.asyncio
async def test_no_suspend_while_a_call_is_running():
    controller = FakeController()
    gate = ControlToolGate(controller, ControlNotifier(controller), hook_idle_suspend=0.2)
    mcp = FastMCP("test")
    mcp.add_middleware(gate)
    started, release = asyncio.Event(), asyncio.Event()

    @mcp.tool(name="Hold")
    async def hold():
        started.set()
        await release.wait()
        return "done"

    watcher = asyncio.create_task(gate.watch_idle())
    try:
        async with Client(mcp) as client:
            call = asyncio.create_task(client.call_tool("Hold"))
            await asyncio.wait_for(started.wait(), 10)
            await asyncio.sleep(0.6)  # 远超空闲时长，但工具还在执行
            assert "suspend" not in controller.events
            release.set()
            await call
    finally:
        await gate.stop_idle_watch(watcher)


@pytest.mark.asyncio
async def test_call_arriving_during_suspend_waits_then_resumes():
    controller = FakeController()
    controller.suspend_delay = 0.3
    mcp, gate = make_server(controller, idle=0.1)
    async with Client(mcp) as client:
        gate._last_activity = time.monotonic()  # 从连接完成后开始计空闲
        watcher = asyncio.create_task(gate.watch_idle())
        try:
            await asyncio.sleep(0.2)  # 此时卸载线程正在执行
            assert gate._idle_lock.locked()
            started = time.monotonic()
            result = await client.call_tool("Click")
            assert "clicked" in str(result.content)
            assert time.monotonic() - started >= 0.1  # 等卸载做完才继续
        finally:
            await gate.stop_idle_watch(watcher)
    assert controller.events[:4] == ["suspend", "resume", ("begin", "Click"), "click"]


@pytest.mark.asyncio
async def test_failed_resume_reports_unavailable_and_next_call_retries():
    controller = FakeController()
    mcp, gate = make_server(controller, idle=0.2)
    watcher = asyncio.create_task(gate.watch_idle())
    try:
        async with Client(mcp) as client:
            await asyncio.sleep(0.6)
            controller.resume_error = RuntimeError("no interactive desktop")
            failed = await client.call_tool("Click", raise_on_error=False)
            assert failed.is_error and "CONTROL_UNAVAILABLE" in str(failed.content)
            controller.resume_error = None
            ok = await client.call_tool("Click")
            assert "clicked" in str(ok.content)
    finally:
        await gate.stop_idle_watch(watcher)
    assert controller.events.count("resume") == 1


@pytest.mark.asyncio
async def test_zero_keeps_hooks_resident():
    controller = FakeController()
    mcp, gate = make_server(controller, idle=0)
    watcher = asyncio.create_task(gate.watch_idle())
    await asyncio.sleep(0.1)
    assert watcher.done()  # 0 表示上游行为：空闲检查直接退出
    async with Client(mcp) as client:
        await client.call_tool("Click")
    await gate.stop_idle_watch(watcher)
    assert controller.events == [("begin", "Click"), "click", ("end", 7)]


@pytest.mark.asyncio
async def test_shutdown_waits_for_in_flight_suspend():
    controller = FakeController()
    controller.suspend_delay = 0.4
    gate = ControlToolGate(controller, ControlNotifier(controller), hook_idle_suspend=0.1)
    watcher = asyncio.create_task(gate.watch_idle())
    await asyncio.sleep(0.2)  # 卸载线程已开始、尚未结束
    assert controller.events == []
    await gate.stop_idle_watch(watcher)
    # 关闭流程必须等卸载线程做完，否则会与随后的 controller.stop() 并发
    assert controller.events == ["suspend"]


@pytest.mark.asyncio
async def test_cancelled_resume_returns_at_once_but_keeps_lock_until_done():
    controller = FakeController()
    controller.resume_delay = 0.4
    gate = ControlToolGate(controller, ControlNotifier(controller), hook_idle_suspend=60)
    gate._hooks_suspended = True
    caller = asyncio.create_task(gate._resume_if_idle())
    await asyncio.sleep(0.1)
    started = time.monotonic()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert time.monotonic() - started < 0.1  # 立即返回，不在反复取消里空转
    assert gate._idle_lock.locked() and gate._hooks_suspended  # 装回仍在进行，锁不放
    await asyncio.sleep(0.5)
    assert not gate._idle_lock.locked() and not gate._hooks_suspended
    assert controller.events == ["resume"]


@pytest.mark.asyncio
async def test_settle_period_survives_cancelled_first_call(monkeypatch):
    monkeypatch.setattr(control_notifications, "HOOK_RESUME_SETTLE", 0.4)
    controller = FakeController()
    gate = ControlToolGate(controller, ControlNotifier(controller), hook_idle_suspend=60)
    gate._hooks_suspended = True
    first = asyncio.create_task(gate._resume_if_idle())
    await asyncio.sleep(0.1)  # 已装回，正处于观察期
    assert controller.events == ["resume"]
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    started = time.monotonic()
    await gate._resume_if_idle()
    assert time.monotonic() - started >= 0.2  # 后续调用仍要等完剩余观察期


# ---------------------------------------------------------------- 真实控制器
def fake_monitor(monkeypatch, owner):
    monkeypatch.setattr(control, "_interactive_desktop", lambda: True)
    monkeypatch.setattr(control, "_physical_input_held", lambda: False)

    def run():
        owner._thread_beat = control.time.monotonic()
        owner._ready.set()
        owner._stop.wait()

    monkeypatch.setattr(owner, "_run", run)


def test_controller_suspend_stops_monitor_and_resume_restarts(monkeypatch):
    owner = control.ControlCoordinator()
    fake_monitor(monkeypatch, owner)
    owner.start()
    try:
        assert owner.suspend_idle() is True
        assert owner._thread is None
        assert owner.status()["state"] == "unavailable"
        owner.resume_idle()
        assert owner.status()["state"] == "ready"
        token = owner.begin_call("Click")
        owner.checkpoint(token)
        owner.end_call(token)
    finally:
        owner.stop()


def test_controller_keeps_hooks_during_call_and_lease(monkeypatch):
    owner = control.ControlCoordinator()
    fake_monitor(monkeypatch, owner)
    owner.start()
    try:
        token = owner.begin_call("Click")
        assert owner.suspend_idle() is False  # 工具执行中
        owner.end_call(token)
        assert owner.suspend_idle() is False  # 15 秒 AI 租期内
        assert owner._thread is not None
    finally:
        owner.stop()


def test_controller_suspend_is_noop_before_start():
    assert control.ControlCoordinator().suspend_idle() is False


def test_controller_resume_cleans_up_after_failed_stop(monkeypatch):
    owner = control.ControlCoordinator()
    fake_monitor(monkeypatch, owner)
    owner.start()
    real_watchdog = owner._watchdog
    # 模拟看门狗卡在慢探针里：stop() 等它 1 秒超时后抛异常，线程引用残留
    stuck = threading.Thread(target=time.sleep, args=(1.5,), daemon=True)
    stuck.start()
    owner._watchdog = stuck
    with pytest.raises(RuntimeError):
        owner.stop()
    real_watchdog.join(timeout=2.0)
    owner.resume_idle()
    try:
        assert not stuck.is_alive()  # 先等旧线程退出，才重新启动
        assert owner._watchdog is not stuck and owner._watchdog.is_alive()
        assert owner.status()["state"] == "ready"
    finally:
        owner.stop()


def test_controller_resume_with_held_input_blocks_until_release(monkeypatch):
    owner = control.ControlCoordinator()
    fake_monitor(monkeypatch, owner)
    owner.start()
    try:
        assert owner.suspend_idle() is True
        # 卸载期间按下、装回时仍按着：钩子没看到按下事件
        held = [True]
        monkeypatch.setattr(control, "_physical_input_held", lambda: held[0])
        owner.resume_idle()
        assert owner.status()["state"] == "user"
        with pytest.raises(control.ControlBlocked) as blocked:
            owner.begin_call("Click")
        assert blocked.value.code == "PHYSICAL_INPUT_HELD"

        # 按住不动超过 10 秒：仍算用户在用，不能回到 ready
        owner._handle(("tick",))
        owner._last_user = owner._last_physical_event = control.time.monotonic() - 11
        assert owner.status()["state"] == "user"

        # 钩子线程轮询到松开：空闲从松开时算起，再满 10 秒才回到 ready
        held[0] = False
        owner._handle(("tick",))
        assert not owner._resume_held
        assert owner.status()["state"] == "user"
        owner._last_user = owner._last_physical_event = control.time.monotonic() - 11
        assert owner.status()["state"] == "ready"
        token = owner.begin_call("Click")
        owner.end_call(token)
    finally:
        owner.stop()


def test_controller_resume_without_held_input_clears_stale_flag(monkeypatch):
    owner = control.ControlCoordinator()
    fake_monitor(monkeypatch, owner)
    owner.start()
    try:
        assert owner.suspend_idle() is True
        owner._resume_held = True  # 上一轮残留
        owner.resume_idle()
        assert not owner._resume_held
        assert owner.status()["state"] == "ready"
    finally:
        owner.stop()
