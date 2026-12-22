"""Global MCP ownership gate and best-effort session state notifications."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

from windows_mcp.tools.control_status import USER_CONTROL_HINT

logger = logging.getLogger(__name__)

# 默认观察工具不注入鼠标键盘输入，严格策略下仍需等待控制权。
OBSERVATION_TOOLS = frozenset(
    {"DisplayInventory", "Screenshot", "Snapshot", "WaitFor", "Wait", "Find", "ListWindows"}
)
DEFAULT_USER_IDLE_WAIT = 1.0

# 被挡住时给模型的处理建议（随错误码一起返回）
_BLOCKED_HINTS = {
    "USER_CONTROL": (
        "No action was started. AI_CONTROL_AVAILABLE only reports desktop idleness. "
        + USER_CONTROL_HINT
    ),
    "TAKEOVER_PENDING": (
        "The user is moving the mouse to take back control. Stop and ask them whether to continue."
    ),
    "CONTROL_PREEMPTED": (
        "The user took back control in the middle of this action, so it stopped. Do not repeat it "
        "automatically: check what happened (Screenshot/Find) and ask the user before continuing."
    ),
    "PHYSICAL_INPUT_HELD": (
        "A physical key or mouse button is held down. Ask the user to release it, then call again."
    ),
    "CONTROL_UNAVAILABLE": (
        "Desktop control is unavailable (for example the screen is locked or input monitoring failed). "
        "Tell the user; do not retry in a loop."
    ),
}
DEFAULT_HOOK_IDLE_SUSPEND = 300.0
# 空闲卸载的钩子装回后，先等这么久让钩子记下用户正在进行的操作，门控才能看出“用户在用电脑”
HOOK_RESUME_SETTLE = 0.3


def _non_negative_float(source: Any, key: str, default: float) -> float:
    """读取非负浮点配置；非法值、NaN、负数都按默认处理。"""
    try:
        value = float(source.get(key, default))
    except ValueError:
        return default
    if not math.isfinite(value) or value < 0:
        return default
    return value


def gate_options_from_env(env: dict[str, str] | None = None) -> dict[str, Any]:
    """读取门控的本地配置，返回 ControlToolGate 的关键字参数。

    WINDOWS_MCP_USER_IDLE_WAIT：用户刚用过电脑时，操作类工具最多等几秒让用户停手
        （默认 1；0 表示立即报告占用状态）。
    WINDOWS_MCP_OBSERVE_DURING_USER_CONTROL：只读工具是否不受控制权限制
        （默认 1；0 表示恢复上游策略。严格模式始终需要控制权）。
    WINDOWS_MCP_HOOK_IDLE_SUSPEND：多少秒没有任何工具调用就卸掉全局鼠标键盘钩子，
        下一次调用时自动装回（默认 300；0 表示上游行为——钩子常驻）。
    """
    import os

    source = os.environ if env is None else env
    wait = _non_negative_float(source, "WINDOWS_MCP_USER_IDLE_WAIT", DEFAULT_USER_IDLE_WAIT)
    observe = source.get("WINDOWS_MCP_OBSERVE_DURING_USER_CONTROL", "1").strip().lower()
    return {
        "user_idle_wait": wait,
        "observation_tools": () if observe in {"0", "false", "no", "off"} else OBSERVATION_TOOLS,
        "hook_idle_suspend": _non_negative_float(
            source, "WINDOWS_MCP_HOOK_IDLE_SUSPEND", DEFAULT_HOOK_IDLE_SUSPEND
        ),
    }


@dataclass
class _Session:
    session: Any
    loop: asyncio.AbstractEventLoop
    last_seen: float


class ControlNotifier:
    """Send state transitions to live MCP sessions without holding control locks."""

    def __init__(self, controller: Any, *, ttl: float = 60.0) -> None:
        self.controller = controller
        self.ttl = ttl
        self._sessions: dict[int, _Session] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reaper: asyncio.Task | None = None
        self._state = "unavailable"
        self._generation = -1
        self._active = False
        self._subscribed = False
        self.push_enabled = True
        self._pending: list[dict] = []
        self._flush_handle: asyncio.TimerHandle | None = None
        self._send_tasks: set[asyncio.Task] = set()

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._active = True
        initial = self.controller.status()
        self._state = initial["state"]
        self._generation = initial["generation"]
        if not self._subscribed:
            self.controller.subscribe(self._on_state)
            self._subscribed = True
        self._reaper = self._loop.create_task(self._reap())

    async def close(self) -> None:
        self._active = False
        if self._flush_handle:
            self._flush_handle.cancel()
            self._flush_handle = None
        self._pending.clear()
        if self._reaper:
            self._reaper.cancel()
            try:
                await self._reaper
            except asyncio.CancelledError:
                pass
            self._reaper = None
        tasks = tuple(self._send_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._send_tasks.clear()
        self._sessions.clear()
        self._loop = None

    def remember(self, context: MiddlewareContext) -> None:
        """Refresh only sessions seen in a real request; stateless sessions expire."""
        if not self._active or not self.push_enabled or context.fastmcp_context is None:
            return
        request_loop = asyncio.get_running_loop()
        if request_loop is not self._loop:
            # A session on another event loop cannot be sent or awaited safely
            # by this server's notifier; the next tool response remains the fallback.
            return
        try:
            session = context.fastmcp_context.session
        except RuntimeError:
            return
        self._sessions[id(session)] = _Session(session, request_loop, time.monotonic())

    async def _reap(self) -> None:
        while self._active:
            await asyncio.sleep(10)
            cutoff = time.monotonic() - self.ttl
            for key, value in tuple(self._sessions.items()):
                if value.last_seen < cutoff or value.loop.is_closed():
                    self._sessions.pop(key, None)

    def _on_state(self, status: dict) -> None:
        loop = self._loop
        if not self._active or loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._enqueue, status.copy())
        except RuntimeError:
            # Shutdown can close the event loop between the check and scheduling.
            logger.debug("Control event loop closed before notification dispatch")

    def _enqueue(self, status: dict) -> None:
        if not self._active:
            return
        self._pending.append(status)
        if self._flush_handle is None:
            # State callbacks can race after releasing the coordinator lock.
            # A short batch sorts by generation before notifying clients.
            self._flush_handle = asyncio.get_running_loop().call_later(0.02, self._flush)

    def _flush(self) -> None:
        self._flush_handle = None
        pending, self._pending = self._pending, []
        for status in sorted(pending, key=lambda item: item["generation"]):
            self._dispatch(status)

    def _dispatch(self, status: dict) -> None:
        if not self._active:
            return
        if status["generation"] <= self._generation:
            return  # Cross-thread delivery can reorder old state events.
        self._generation = status["generation"]
        previous, current = self._state, status["state"]
        self._state = current
        event = None
        if current == "user" and previous in ("ready", "ai", "takeover_pending"):
            event = "USER_CONTROL"
        elif current == "ready" and previous == "user":
            event = "AI_CONTROL_AVAILABLE"
        if event is None:
            return
        cutoff = time.monotonic() - self.ttl
        for key, value in tuple(self._sessions.items()):
            if value.last_seen < cutoff or value.loop.is_closed():
                self._sessions.pop(key, None)
                continue
            task = value.loop.create_task(self._send(key, value, event, status))
            self._send_tasks.add(task)
            task.add_done_callback(self._send_tasks.discard)

    async def _send(self, key: int, entry: _Session, event: str, status: dict) -> None:
        if not self._active:
            return
        try:
            await entry.session.send_log_message(
                level="notice",
                data={"event": event, "status": status},
                logger="windows-mcp.control",
            )
        except Exception:
            self._sessions.pop(key, None)
            logger.debug("MCP control notification failed; session removed", exc_info=True)


class ControlToolGate(Middleware):
    """Apply one configured ownership policy at the MCP boundary."""

    def __init__(
        self,
        controller: Any,
        notifier: ControlNotifier,
        *,
        user_idle_wait: float = 0.0,
        observation_tools: frozenset[str] | tuple[str, ...] = (),
        hook_idle_suspend: float = 0.0,
    ) -> None:
        self.controller = controller
        self.notifier = notifier
        self._call_lock = asyncio.Lock()
        # 本地补丁（默认值等同上游行为，由 gate_options_from_env 打开）：
        # user_idle_wait  用户在用电脑时，操作类工具最多等几秒让其停手，而不是立即报错
        # observation_tools  只读工具不检查控制权、不占用 AI 控制租期
        # hook_idle_suspend  这么多秒没有工具调用就卸掉全局钩子，下次调用前装回（0 = 常驻）
        self.user_idle_wait = max(0.0, float(user_idle_wait))
        self.observation_tools = frozenset(observation_tools)
        self.hook_idle_suspend = max(0.0, float(hook_idle_suspend))
        self._idle_lock = asyncio.Lock()  # 串行化钩子的装卸；装卸线程结束时才释放
        self._hooks_suspended = False
        self._inflight = 0  # 已进入门控、尚未返回的调用数（含排队等锁的）
        self._last_activity = time.monotonic()
        self._settle_until = 0.0  # 刚装回钩子后的观察期截止时间

    async def watch_idle(self) -> None:
        """hook_idle_suspend 秒内没有任何工具调用，就卸掉全局鼠标键盘钩子。

        每个会话各有一个 windows-mcp 实例，每个实例的低级钩子都会串行拖慢每一次鼠标移动；
        空闲实例卸掉钩子后对鼠标零影响，下一次工具调用时由 _resume_if_idle 装回。
        由服务 lifespan 作为后台任务启动，关闭时用 stop_idle_watch 停止。
        """
        if self.hook_idle_suspend <= 0:
            return
        interval = min(30.0, self.hook_idle_suspend / 4)
        while True:
            await asyncio.sleep(interval)
            if (
                self._hooks_suspended
                or self._inflight
                or time.monotonic() - self._last_activity < self.hook_idle_suspend
            ):
                continue
            await self._suspend_idle()

    async def stop_idle_watch(self, task: asyncio.Task | None) -> None:
        """停止空闲检查；若钩子正在装卸，等它做完再返回，避免与关闭流程并发。"""
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self._idle_lock:  # 装卸线程结束时才会释放这把锁
            pass

    def _change_hooks(
        self, func: Callable[[], Any], done: Callable[[asyncio.Future], None]
    ) -> asyncio.Future:
        """在线程中装卸钩子。调用方必须已持有 _idle_lock，线程结束、done 处理完才释放。

        这样调用方被取消时可以立即返回（不会在 AnyIO 的反复取消里空转），
        而下一次装卸和关闭流程仍然要等这次做完，不会并发。
        """

        def finish(worker: asyncio.Future) -> None:
            try:
                done(worker)
            finally:
                self._idle_lock.release()

        worker = asyncio.ensure_future(asyncio.to_thread(func))
        worker.add_done_callback(finish)
        return worker

    async def _suspend_idle(self) -> None:
        await self._idle_lock.acquire()
        if self._hooks_suspended or self._inflight or self._call_lock.locked():
            self._idle_lock.release()
            return

        def done(worker: asyncio.Future) -> None:
            try:
                self._hooks_suspended = bool(worker.result())
            except BaseException:
                # 停止失败时监控线程可能不完整：按已卸载处理，下一次调用会清理后重新装回
                self._hooks_suspended = True
                logger.warning("Could not suspend idle input hooks", exc_info=True)

        worker = self._change_hooks(self.controller.suspend_idle, done)
        with contextlib.suppress(Exception):  # 失败已在 done 里处理
            await asyncio.shield(worker)

    async def _resume_if_idle(self) -> None:
        """钩子已被空闲卸载时先装回；刚装回的观察期内所有调用都要等。"""
        if self._hooks_suspended or self._idle_lock.locked():
            await self._resume_hooks()
        delay = self._settle_until - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)

    async def _resume_hooks(self) -> None:
        await self._idle_lock.acquire()
        if not self._hooks_suspended:
            self._idle_lock.release()
            return

        def done(worker: asyncio.Future) -> None:
            try:
                worker.result()
            except BaseException:
                # 装不回时保持“已卸载”：本次调用按控制不可用处理，下一次调用再试
                logger.warning("Could not resume input hooks", exc_info=True)
            else:
                self._hooks_suspended = False
                # 观察期从装回完成时算起，让钩子先记下用户正在进行的操作；
                # 用截止时间而不是在这里 sleep，被取消的调用也不会让后续调用跳过观察期
                self._settle_until = time.monotonic() + HOOK_RESUME_SETTLE

        worker = self._change_hooks(self.controller.resume_idle, done)
        with contextlib.suppress(Exception):  # 失败已在 done 里处理
            await asyncio.shield(worker)

    @staticmethod
    def _blocked_code(status: dict) -> str:
        return {"user": "USER_CONTROL", "takeover_pending": "TAKEOVER_PENDING"}.get(
            status["state"], "CONTROL_UNAVAILABLE"
        )

    async def _wait_for_user_idle(self) -> None:
        """操作类工具开始前：用户正在用电脑就先等他停手，最多 user_idle_wait 秒。"""
        from windows_mcp.desktop.control import ControlBlocked

        status = self.controller.status()
        if status["state"] in ("ready", "ai"):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.user_idle_wait
        while True:
            if status["state"] in ("ready", "ai"):
                return
            remaining = deadline - loop.time()
            # 若本次预算赶不上空闲期限，继续等待也不会让这个请求开工。
            if (
                status["state"] != "user"
                or remaining <= 0
                or status.get("wait_seconds", 0.0) > remaining
            ):
                raise self._blocked(ControlBlocked(self._blocked_code(status), status))
            await asyncio.sleep(min(0.25, remaining))
            status = self.controller.status()

    async def _run_observation(self, context: MiddlewareContext, call_next: Callable) -> Any:
        """只读工具：与操作类工具串行（共用调用锁），但不检查控制权、不申请租期。"""
        async with self._call_lock:
            return await call_next(context)

    @staticmethod
    def _blocked(exc: Exception) -> ToolError:
        payload = {"code": exc.code, "status": exc.status}
        hint = _BLOCKED_HINTS.get(exc.code)
        if hint:
            # 实战中模型拿到 USER_CONTROL 只会 Wait 10 秒再试、反复空转；告诉它该怎么做
            payload["hint"] = hint
        return ToolError(json.dumps(payload, ensure_ascii=False))

    async def _begin_call(self, name: str) -> int:
        """Wait for the visible lease off-loop, retaining ownership on cancel."""
        worker = asyncio.create_task(asyncio.to_thread(self.controller.begin_call, name))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # The worker cannot be stopped safely mid-ack. Keep the gate lock
            # until it finishes, then balance a lease created after cancellation.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled():
                try:
                    token = worker.result()
                except Exception:
                    pass  # A failed begin_call never created a usable lease.
                else:
                    self.controller.end_call(token)
            raise

    async def on_call_tool(self, context: MiddlewareContext, call_next: Callable) -> Any:
        # 记录调用活动供空闲卸钩子判断；钩子已被卸载时先装回再走门控
        self._inflight += 1
        self._last_activity = time.monotonic()
        try:
            await self._resume_if_idle()
            return await self._gate_call_tool(context, call_next)
        finally:
            self._inflight -= 1
            self._last_activity = time.monotonic()

    async def _gate_call_tool(self, context: MiddlewareContext, call_next: Callable) -> Any:
        self.notifier.remember(context)
        name = context.message.name
        if name == "ControlStatus":
            return await call_next(context)
        if not self.controller.enabled:
            # Explicit opt-out only: a failed enabled controller still fails closed.
            # Keep shared desktop operations serialized, without creating a lease.
            async with self._call_lock:
                return await call_next(context)
        # 严格模式下观察工具也要取得控制权。仅 ControlStatus 可以随时查询。
        observation = name in self.observation_tools or (
            name == "VisualLoop"
            and "Screenshot" in self.observation_tools
            and (getattr(context.message, "arguments", None) or {}).get("mode", "observe") == "observe"
        )
        if observation and self.controller.policy != "strict":
            return await self._run_observation(context, call_next)
        from windows_mcp.tools.control_policy import requires_control

        if not requires_control(
            self.controller.policy, name, getattr(context.message, "arguments", None)
        ):
            # Background work neither waits for the desktop lock nor creates a lease.
            # Resource-specific serialization (such as the UIA worker) still applies.
            return await call_next(context)
        # Waiting behind an already running external command must not hide a
        # user takeover. Poll ownership while waiting, then recheck under lock.
        from windows_mcp.desktop.control import ControlBlocked

        def reject_user_state() -> None:
            status = self.controller.status()
            if status["state"] not in ("ready", "ai"):
                raise self._blocked(ControlBlocked(self._blocked_code(status), status))

        # 先等用户停手（最多 user_idle_wait 秒），为 0 时等同上游的立即检查
        await self._wait_for_user_idle()
        while True:
            try:
                await asyncio.wait_for(self._call_lock.acquire(), timeout=0.1)
                break
            except asyncio.TimeoutError:
                reject_user_state()
        try:
            try:
                token = await self._begin_call(name)
            except Exception as exc:
                from windows_mcp.desktop.control import ControlBlocked

                if not isinstance(exc, ControlBlocked):
                    raise
                raise self._blocked(exc) from exc
            from windows_mcp.desktop.control_context import (
                current_token,
                current_steps,
                current_request_closed,
                StepCounter,
                get_step_count,
            )

            context_token = current_token.set(token)
            steps_token = current_steps.set(StepCounter())
            # A worker may outlive this await. Revoke only this request, not the
            # shared ownership generation used by subsequent calls.
            request_closed = threading.Event()
            request_marker = current_request_closed.set(request_closed)
            try:
                # A synchronous indicator failure can invalidate the lease
                # during begin_call's state notification.
                self.controller.checkpoint(token)
                return await call_next(context)
            except Exception as exc:
                from windows_mcp.desktop.control import ControlBlocked
                from windows_mcp.desktop.control_ledger import InputUnavailable

                if isinstance(exc, ControlBlocked):
                    raise self._blocked(exc) from exc
                if isinstance(exc, InputUnavailable):
                    status = self.controller.status()
                    status["executed_steps"] = get_step_count()
                    code = (
                        "CONTROL_UNAVAILABLE"
                        if status["state"] == "unavailable"
                        else "CONTROL_PREEMPTED"
                    )
                    raise self._blocked(ControlBlocked(code, status)) from exc
                raise
            finally:
                request_closed.set()
                current_request_closed.reset(request_marker)
                current_steps.reset(steps_token)
                current_token.reset(context_token)
                self.controller.end_call(token)
        finally:
            self._call_lock.release()
