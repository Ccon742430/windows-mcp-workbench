"""Desktop ownership; hooks fail open on stale heartbeats without waiting for locks."""

from __future__ import annotations

import ctypes
import math
import queue
import threading
import time
from typing import Callable
from windows_mcp.desktop.control_context import (
    current_token,
    current_steps,
    current_request_closed,
    get_step_count,
)
from windows_mcp.desktop.control_ledger import InputLedger
from windows_mcp.desktop import control_hooks
from windows_mcp.desktop.control_worker import run_control_worker
from windows_mcp.desktop.control_win32 import (
    _MouseHookData as _MouseHookData,  # Keep hook test helpers on this module.
    _KeyHookData as _KeyHookData,
    _user32,
    _key,
    _interactive_desktop,
    run_input_monitor,
)


# 装回钩子时要检查的按键——鼠标左/右/中/X1/X2 键、Shift/Ctrl/Alt、左右 Win。
# 修饰键不一定有自动重复（只有最后按下的键才重复），钩子装回后可能一直看不到它
_RESUME_HELD_VKS = (0x01, 0x02, 0x04, 0x05, 0x06, 0x10, 0x11, 0x12, 0x5B, 0x5C)


def _physical_input_held() -> bool:
    """当前是否有鼠标键或修饰键被按住（实时查询，物理与注入的松开都能看到）。"""
    return any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in _RESUME_HELD_VKS)


class ControlBlocked(RuntimeError):
    def __init__(self, code: str, status: dict):
        self.code = code
        self.status = status
        super().__init__(f"{code}: {status['state']}")


class ControlCoordinator:
    def __init__(self, mouse_takeover_units: int = 500, mouse_takeover_pixels: int = 500):
        self.mouse_takeover_units = mouse_takeover_units
        self.mouse_takeover_pixels = mouse_takeover_pixels  # Legacy config; no pixel fallback.
        # Set once by the server lifespan before any tools or hooks start.
        self.enabled = True
        self.idle_timeout_seconds = 10.0
        self.policy = "relaxed"
        self._lock = threading.Lock()
        self._state = "unavailable"
        self._generation = 0
        self._active_calls = 0
        self._lease_until = 0.0
        self._last_user = 0.0
        self._last_physical_event = 0.0  # Written before hook events enter the queue.
        self._last_move = 0.0
        self._motion_since = 0.0
        self._raw_distance = 0.0
        self._raw_device: int | None = None
        self._listeners_lock = threading.Lock()
        self._listeners: list[Callable[[dict], None]] = []
        self.input_ledger = InputLedger()
        self._health_probe: Callable[[], bool] | None = None
        self._begin_notification = threading.local()
        self._visual_armed = False
        self._visual_paused = False
        self._visual_event_stamp = 0.0
        self._events: queue.Queue[tuple] = queue.Queue(maxsize=4096)
        self._stop = threading.Event()
        self._release_requested = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._startup_error: Exception | None = None
        self._thread_beat = 0.0
        self._suppress = False  # Atomic snapshot read by the hook callbacks.
        self._deadline = 0.0
        self._emergency = False
        self._fast_takeover = False
        self._fast_pending = False
        self._rotating = False
        self._pressed: set[int] = set()
        self._mouse_down: set[int] = set()
        self._delivered_keys: set[int] = set()
        self._delivered_mouse: set[int] = set()
        self._quarantine: set[int] = set()
        self._mouse_hook = None
        self._key_hook = None
        self._mouse_callback = None
        self._key_callback = None
        self._window_callback = None
        self._rotate = False
        self._fault_token = object()
        self._rehook_completed = None
        # 装回钩子时已有按键/鼠标键按着；看门狗每轮 tick 轮询，松开后才清除
        self._resume_held = False
        # 钩子每收到一次真实的按下（键盘按下、鼠标按下、滚轮）就加 1（只有钩子线程写）；
        # _gap_press_seq 是最近一次“没有工具在执行”开始时的计数，两者不等 = 间隙里用户按过键
        self._press_seq = 0
        self._gap_press_seq = 0
        # 当前调用开始时的放行计数。调用期间被拦截的按下不计数，所以这期间计数变了
        # 就说明有按下漏过了拦截（用户在用电脑）
        self._call_press_seq = 0
        self._reactive_stamp: float | None = None
        self._reactive_due = 0.0

    def subscribe(self, callback: Callable[[dict], None]) -> Callable[[], None]:
        # 订阅和取消运行在事件循环中，不能排在物理输入清理之后。
        with self._listeners_lock:
            self._listeners.append(callback)

        # 临时等待者在返回、超时或取消后解除自己的订阅，常驻监听器不受影响。
        def unsubscribe() -> None:
            with self._listeners_lock:
                self._listeners.remove(callback)

        return unsubscribe

    def set_health_probe(self, probe: Callable[[], bool]) -> None:
        """Require the visual indicator to stay alive during AI control."""
        self._health_probe = probe

    def visible_ack_required(self) -> bool:
        """Only a new MCP lease must wait for its visual acknowledgement."""
        return bool(getattr(self._begin_notification, "active", False))

    def arm_visible(self, generation: int) -> None:
        """Suppress physical input only after the AI indicator is visible."""
        with self._lock:
            if self._state != "ai" or self._generation != generation or self._visual_paused:
                return
            if (
                self._stop.is_set()
                or self._last_physical_event != self._visual_event_stamp
                or self._pressed
                or self._mouse_down
                or self._fast_takeover
                or self._fast_pending
                or self._emergency
            ):
                return
            self.input_ledger.enable()
            self._visual_armed = True
            # 只在有工具正在执行时拦截物理输入，操作间隙不吞用户的按键
            if self._active_calls:
                self._deadline = time.monotonic() + 1.0
                self._suppress = True
            if self._stop.is_set() or self._last_physical_event != self._visual_event_stamp:
                self._suppress = False
                self._visual_armed = False
                self.input_ledger.block_new()

    def pause_for_capture(self) -> int | None:
        """Release physical input before an AI indicator is hidden for capture."""
        with self._lock:
            if self._state != "ai" or not self._visual_armed:
                return None
            self._suppress = False
            self._visual_armed = False
            self._visual_paused = True
            self._visual_event_stamp = self._last_physical_event
            self.input_ledger.block_new()
            return self._generation

    def resume_after_capture(self, generation: int | None, *, restored: bool) -> None:
        """Re-arm only after the indicator is restored and no user event occurred."""
        if generation is None:
            return
        if not restored or (self._health_probe is not None and not self._health_probe()):
            self._fail_open()
            return
        with self._lock:
            if generation == self._generation:
                self._visual_paused = False
        self.arm_visible(generation)

    def _snapshot_locked(self, now: float) -> dict:
        state = (
            "disabled"
            if not self.enabled
            else "unavailable"
            if self._emergency or self._stop.is_set() or self._state == "unavailable"
            else "user"
            if self._fast_takeover
            else "takeover_pending"
            if self._fast_pending and self._state == "ai"
            else self._state
        )
        last_input = max(self._last_user, self._last_physical_event)
        wait = max(0.0, last_input + self.idle_timeout_seconds - now) if state == "user" else 0.0
        return {
            "state": state,
            "generation": self._generation,
            "wait_seconds": wait,
            "enabled": self.enabled,
            "policy": self.policy,
            "idle_timeout_seconds": self.idle_timeout_seconds,
        }

    def snapshot_nowait(self) -> dict | None:
        """等待到期时只取当前快照，不再排队等待控制锁或驱动状态转换。"""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._snapshot_locked(time.monotonic())
        finally:
            self._lock.release()

    def status(self) -> dict:
        if not self.enabled:
            # A read must not tick ownership or release holds between MCP calls.
            return self._snapshot_locked(time.monotonic())
        if self._emergency:
            self._mark_unavailable()
        now = time.monotonic()
        with self._lock:
            changed = self._set_locked("unavailable") if self._emergency else self._tick_locked(now)
            result = self._snapshot_locked(now)
        if changed:
            self._notify(result)
        return result

    def _notify(self, result: dict) -> None:
        if result["state"] != "ai":
            # Serialize hold cleanup against a new lease, before any listener
            # can wait on a visual effect or an MCP transport.
            with self._lock:
                if result["generation"] != self._generation:
                    return
                try:
                    self.input_ledger.release_all()
                except Exception:
                    self._fail_open()
                    self._set_locked("unavailable")
                    result = self._snapshot_locked(time.monotonic())
        with self._listeners_lock:
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener(result)
            except Exception:
                pass  # A disconnected MCP session must not hold desktop control.

    def _set_locked(self, state: str) -> bool:
        if state == self._state:
            return False
        self._state = state
        if state != "ai":
            self.input_ledger.block_new()
        self._generation += 1
        self._visual_armed = state == "ai" and self._health_probe is None
        self._visual_paused = False
        self._visual_event_stamp = self._last_physical_event
        self._raw_distance = 0.0
        self._raw_device = None
        if state == "ai":
            self._motion_since = time.monotonic()
        if state != "takeover_pending":
            self._fast_pending = False
        self._suppress = self._visual_armed and not self._emergency
        if self._stop.is_set():
            self._suppress = False
            self.input_ledger.block_new()
        self._deadline = time.monotonic() + 1.0 if self._suppress else 0.0
        return True

    def _tick_locked(self, now: float) -> bool:
        # 视觉循环的事件线程若停滞，由已有看门狗独立交还控制并清空按键台账。
        if (
            self._state == "ai"
            and self._active_calls
            and self._reactive_stamp is not None
            and self._interrupted_locked()
        ):
            self._last_user = now
            return self._set_locked("user")
        if (
            self._state == "ai"
            and not self._active_calls
            and self._press_seq != self._gap_press_seq
        ):
            # 操作间隙里用户按了键/点了鼠标/滚了滚轮，立即交还控制。按钩子当场累加的计数判断：
            # 不依赖看门狗处理排队事件（下一次调用可能抢先开始），也不受时钟精度影响（Windows 约 15 ms）
            self._last_user = now
            return self._set_locked("user")
        # Zero means no input has been observed, even with a timeout longer than uptime.
        stamp = self._last_physical_event
        recent = stamp > 0 and now - stamp < self.idle_timeout_seconds
        if self._state == "ready" and recent:
            self._last_user = self._last_physical_event
            return self._set_locked("user")
        if (
            self._state == "user"
            and not self._pressed
            and not self._mouse_down
            and not self._resume_held  # 装回时按着的键还没松开
            and now - max(self._last_user, self._last_physical_event) >= self.idle_timeout_seconds
        ):
            return self._set_locked("ready")
        if self._state == "ai" and not self._active_calls and now >= self._lease_until:
            if recent:
                self._last_user = self._last_physical_event
                return self._set_locked("user")
            return self._set_locked("ready")
        return False

    def begin_call(self, name: str) -> int:
        if self._emergency:
            self._mark_unavailable()
        now = time.monotonic()
        blocked: ControlBlocked | None = None
        changed = False
        with self._lock:
            # 租期内（操作间隙中）的新调用先恢复拦截、再检查间隙放行计数（_tick_locked）：
            # 先拦后查——检查之前放行的按下会被计数查到，之后的会被拦住；没能开始执行就撤销拦截
            pre_armed = (
                self._state == "ai"
                and not self._active_calls
                and self._visual_armed
                and not self._emergency
            )
            if pre_armed:
                self._deadline = time.monotonic() + 1.0
                self._suppress = True
            seq_before = self._press_seq
            physical_before = self._last_physical_event
            try:
                changed = self._set_locked("unavailable") if self._emergency else self._tick_locked(now)
                if self._pressed or self._mouse_down or self._resume_held:
                    raise ControlBlocked("PHYSICAL_INPUT_HELD", self._snapshot_locked(now))
                if (
                    self._stop.is_set()
                    or self._emergency
                    or self._fast_takeover
                    or self._fast_pending
                    or self._rotating
                    or self._visual_paused
                    or self._state not in ("ready", "ai")
                ):
                    status = self._snapshot_locked(now)
                    code = {"user": "USER_CONTROL", "takeover_pending": "TAKEOVER_PENDING"}.get(
                        status["state"], "CONTROL_UNAVAILABLE"
                    )
                    raise ControlBlocked(code, status)
                try:
                    self.input_ledger.enable()  # Any failed release keeps the lease closed.
                except RuntimeError:
                    self._fail_open()
                    changed = self._set_locked("unavailable") or changed
                    raise ControlBlocked("CONTROL_UNAVAILABLE", self._snapshot_locked(now)) from None
                # stop() may run while enable() waits for the input ledger lock.
                if self._stop.is_set():
                    self.input_ledger.block_new()
                    raise ControlBlocked("CONTROL_UNAVAILABLE", self._snapshot_locked(now))
                changed = self._set_locked("ai") or changed
                self._active_calls += 1
                if self._press_seq != seq_before:
                    # 开始调用的过程中有按下被放行给了程序（例如租期刚过期、预拦截被状态切换清掉，
                    # 又在等输入台账锁时用户滚了滚轮）：用户在用电脑，不执行
                    self._active_calls -= 1
                    self._last_user = now
                    changed = self._set_locked("user") or changed
                    raise ControlBlocked("USER_CONTROL", self._snapshot_locked(now))
                self._call_press_seq = self._press_seq
                # 实时循环会边看边按。采样过程中有实体输入就结束，不等鼠标移动累积到阈值。
                self._reactive_stamp = physical_before if name == "VisualLoop" else None
                self._reactive_due = 0.0
            except ControlBlocked as exc:
                if pre_armed and not self._active_calls:
                    self._suppress = False  # 只关拦截，不清零 deadline（见 end_call）
                blocked = exc
            except BaseException:
                if pre_armed and not self._active_calls:
                    self._suppress = False
                raise
            if blocked is None:
                token = self._generation
                result = self._snapshot_locked(now)
        if blocked is not None:
            if changed:
                # 检查过程中状态变了（如转为用户在用）也要先通知提示框，否则它会一直亮着
                self._notify(blocked.status)
            raise blocked
        if changed:
            self._begin_notification.active = True
            try:
                self._notify(result)
            finally:
                self._begin_notification.active = False
        return token

    def _interrupted_locked(self) -> bool:
        return self._press_seq != self._call_press_seq or (
            self._reactive_stamp is not None
            and (
                self._last_physical_event != self._reactive_stamp
                or 0 < self._reactive_due <= time.monotonic()
            )
        )

    def checkpoint(self, token: int) -> None:
        changed = False
        with self._lock:
            now = time.monotonic()
            if self._active_calls and self._interrupted_locked():
                # 调用期间有按下漏过了拦截（放行判断与计数之间插入了新调用、提示框还没亮等）：
                # 用户在用电脑，立即交还
                self._last_user = now
                changed = self._set_locked("user")
            request_closed = current_request_closed.get()
            if (
                (request_closed is not None and request_closed.is_set())
                or self._stop.is_set()
                or self._state != "ai"
                or self._generation != token
                or self._fast_takeover
                or self._fast_pending
                or self._rotating
                or self._emergency
                or not self._suppress
            ):
                status = self._snapshot_locked(now)
                status["executed_steps"] = get_step_count()
                blocked = ControlBlocked("CONTROL_PREEMPTED", status)
            else:
                blocked = None
                if self._reactive_stamp is not None:
                    self._reactive_due = now + 0.25
            result = self._snapshot_locked(now) if changed else None
        if changed:
            self._notify(result)
        if blocked is not None:
            raise blocked

    def checkpoint_current(self) -> None:
        """Validate each desktop input step inside a guarded MCP call."""
        token = current_token.get()
        if token is not None:
            self.checkpoint(token)

    def record_step_current(self) -> None:
        counter = current_steps.get()
        if current_token.get() is not None and counter is not None:
            counter.value += 1

    def physical_key_down(self, vk: int) -> bool:
        # A swallowed physical down did not reach the app, so the AI must
        # release its own injected down when its tool is preempted. Hook
        # callbacks mutate this set concurrently: use atomic membership checks
        # rather than iterating it while resolving left/right modifiers.
        normalized = _key(vk)
        aliases = {
            0x10: (0x10, 0xA0, 0xA1),
            0x11: (0x11, 0xA2, 0xA3),
            0x12: (0x12, 0xA4, 0xA5),
        }
        return any(key in self._delivered_keys for key in aliases.get(normalized, (vk,)))

    def physical_mouse_down(self, button: str) -> bool:
        return {"left": 1, "right": 2, "middle": 3}[button] in self._delivered_mouse

    def end_call(self, token: int) -> None:
        changed = False
        with self._lock:
            self._active_calls = max(0, self._active_calls - 1)
            if not self._active_calls:
                leaked = self._interrupted_locked()
                self._reactive_stamp = None
                self._reactive_due = 0.0
                # 先记下间隙起点的放行计数、再放开拦截。钩子只数放行的按下：放开前被拦的不计，
                # 放开后放行的一定计入间隙
                self._gap_press_seq = self._press_seq
                # 没有工具在执行就立即放开物理输入，操作间隙的按键照常送达。
                # 只关 _suppress、不清零 _deadline：钩子若刚读到旧的“正在拦截”、再读到 deadline 为 0，
                # 会误以为看门狗失效而 fail_open
                self._suppress = False
                if leaked and self._state == "ai":
                    # 调用期间有按下漏过了拦截且没被检查点发现：交还控制，而不是吸收进间隙基线
                    now = time.monotonic()
                    self._last_user = now
                    changed = self._set_locked("user")
                    result = self._snapshot_locked(now)
            if self._state in ("ai", "takeover_pending") and not self._active_calls:
                self._lease_until = time.monotonic() + 15.0
        if changed:
            self._notify(result)

    def suspend_idle(self) -> bool:
        """空闲时卸掉全局鼠标键盘钩子和原始输入监听，返回是否真的卸了。

        低级钩子是同步的，每个 windows-mcp 实例都会给每一次物理鼠标移动加一段延迟；
        多个会话各开一个实例时光标明显跟不上手。没有工具在执行、AI 租期也已结束时才卸载。
        """
        self.status()  # 先结算已过期的 AI 租期，避免停留在 "ai" 状态
        with self._lock:
            busy = self._active_calls or self._state in ("ai", "takeover_pending")
            if self._thread is None or busy:
                return False
        self.stop()
        return True

    def resume_idle(self) -> None:
        """重新装上空闲时卸掉的钩子；失败时抛出异常，控制保持不可用。"""
        if self._thread is not None or self._watchdog is not None:
            # 上次 stop() 因线程没及时退出而失败：先等旧线程退出并补做清理，
            # 否则 start() 会清掉停止信号，旧看门狗与新的并存并误判抢占
            for thread in (self._thread, self._watchdog):
                if thread is not None:
                    thread.join(timeout=3.0)
            self.stop()
        self._resume_held = False
        self.start()
        if _physical_input_held():
            # 卸载期间钩子看不到按下事件：装回时仍有键按着，按“用户正在用电脑”处理，
            # 直到看门狗的 tick 轮询到松开（见 _handle）。不写入 _pressed/_mouse_down：
            # 若松开是注入的，钩子会忽略它，集合就会永远卡住
            now = time.monotonic()
            with self._lock:
                self._resume_held = True
                self._last_physical_event = self._last_user = now
                changed = self._set_locked("user")
                result = self._snapshot_locked(now)
            if changed:
                self._notify(result)

    def start(self) -> None:
        if not self.enabled:
            self.input_ledger.enable()
            return  # No physical input monitor, watchdog, or ownership notifications.
        if self._thread and self._thread.is_alive():
            if self._stop.is_set():
                raise RuntimeError("Previous physical input monitor has not stopped")
            return
        self._stop.clear()
        self._fault_token = object()
        self._rehook_completed = None
        self._release_requested.clear()
        self._ready.clear()
        self._startup_error = None
        if not _interactive_desktop():
            raise RuntimeError("No active interactive desktop for physical input control")
        self.input_ledger.release_all()
        self.input_ledger.enable()
        self._emergency = False
        self._fast_takeover = False
        self._fast_pending = False
        self._rotating = False
        self._thread = threading.Thread(target=self._run, name="windows-mcp-input", daemon=True)
        self._thread.start()
        if not self._ready.wait(3.0) or self._startup_error:
            self.stop()
            raise RuntimeError("Physical input monitor could not start") from self._startup_error
        self._watchdog = threading.Thread(
            target=self._watch, name="windows-mcp-input-watch", daemon=True
        )
        self._watchdog.start()
        with self._lock:
            now = time.monotonic()
            # A new server must not impose a cooldown without physical input.
            elapsed = now - self._last_physical_event
            recent_input = self._last_physical_event > 0 and elapsed < self.idle_timeout_seconds
            if recent_input:
                self._last_user = self._last_physical_event
            self._set_locked("user" if recent_input else "ready")
            result = self._snapshot_locked(now)
        self._notify(result)

    def stop(self) -> None:
        if not self.enabled:
            self.input_ledger.block_new()
            self.input_ledger.release_all()
            return
        self._stop.set()  # Publish shutdown before revoking input permissions.
        self._suppress = False
        self._deadline = 0.0
        self.input_ledger.block_new()
        self._release_requested.set()  # Wake the watchdog before joining it.
        if self._thread:
            self._thread.join(timeout=2.0)
        if self._watchdog:
            self._watchdog.join(timeout=1.0)
        with self._lock:
            changed = self._set_locked("unavailable")
            result = self._snapshot_locked(time.monotonic())
        try:
            self.input_ledger.release_all()
        finally:
            if changed:
                self._notify(result)
        if (self._thread and self._thread.is_alive()) or (
            self._watchdog and self._watchdog.is_alive()
        ):
            raise RuntimeError("Physical input monitor did not stop cleanly")
        self._events = queue.Queue(maxsize=4096)
        self._pressed.clear()
        self._mouse_down.clear()
        self._delivered_keys.clear()
        self._delivered_mouse.clear()
        self._quarantine.clear()
        self._thread = self._watchdog = None

    def _fail_open(self) -> None:
        self._fault_token = object()  # Invalidate any older successful hook installation.
        self._suppress = False
        self._deadline = 0.0
        self.input_ledger.block_new()  # Atomic flag; hooks must never wait for AI injection.
        self._emergency = True
        self._rotate = True
        # Hook callbacks must not wait on SendInput or the ledger lock. Wake
        # the existing watchdog to clear AI holds immediately off-hook.
        self._release_requested.set()

    def _mark_unavailable(self) -> None:
        # Clear injected holds before any visual or MCP listener can delay us.
        self.input_ledger.block_new()
        try:
            self.input_ledger.release_all()
        except Exception:
            pass  # Keep failed holds for the next watchdog/recovery attempt.
        if not self._lock.acquire(blocking=False):
            return
        try:
            changed = self._set_locked("unavailable")
            result = self._snapshot_locked(time.monotonic())
        finally:
            self._lock.release()
        if changed:
            self._notify(result)

    def _recover_after_rehook(
        self, fault=None, *, healthy: bool | None = None, sampled_at: float | None = None
    ) -> None:
        """Reopen the lease only after hooks, display and held inputs are safe."""
        if healthy is not None and sampled_at is None:
            return  # A caller-supplied health result must include its observation time.
        fault = self._fault_token if fault is None else fault

        def current():
            if fault is not self._fault_token or self._stop.is_set():
                return False
            return sampled_at is None or time.monotonic() - sampled_at < 0.25

        if not self._emergency or not current():
            return
        try:
            self.input_ledger.release_all()
            if self.input_ledger.pending():
                return
            # Production supplies its freshly throttled health result. Direct
            # callers must obtain their own proof, never reuse a cached result.
            if healthy is None:
                healthy = (
                    self._health_probe is None or self._health_probe()
                ) and _interactive_desktop()
                sampled_at = time.monotonic()
            if not healthy:
                return
            with self._lock:
                if not current():
                    return
                self.input_ledger.enable()
                if not current():
                    self.input_ledger.block_new()
                    return
                self._emergency = False
                self._fast_takeover = False
                self._fast_pending = False
                self._last_user = time.monotonic()
                changed = self._set_locked("user")
                if not current():
                    self._emergency = True
                    self._set_locked("unavailable")
                    self.input_ledger.block_new()
                    return
                result = self._snapshot_locked(self._last_user)
        except Exception:
            return  # A failed release or health check keeps control unavailable.
        if changed:
            self._notify(result)

    def _queue(self, event: tuple) -> None:
        try:
            self._events.put_nowait(event)
            self._release_requested.set()  # Wake coordination without blocking the hook pump.
        except queue.Full:
            self._fail_open()

    def _physical_mouse(self, code, wparam, lparam):
        return control_hooks.physical_mouse(self, code, wparam, lparam)

    def _physical_key(self, code, wparam, lparam):
        return control_hooks.physical_key(self, code, wparam, lparam)

    def _raw_input(self, lparam) -> None:
        control_hooks.raw_input(self, lparam)

    def _handle(self, event: tuple) -> None:
        if self._resume_held and event[0] == "tick" and not _physical_input_held():
            # 装回钩子时按着的键已松开；和上游一样，空闲从松开时算起
            with self._lock:
                self._resume_held = False
                self._last_user = time.monotonic()
        now = time.monotonic()
        with self._lock:
            if self._emergency:
                changed = self._set_locked("unavailable")
            else:
                changed = self._tick_locked(now)
                kind = event[0]
                if (
                    kind in ("key", "point", "raw")
                    and self._state == "ai"
                    and not self._visual_armed
                ):
                    # Physical input was delivered while the indicator was not armed.
                    self._last_user = now
                    changed = self._set_locked("user") or changed
                # The tick above may expire the AI lease before this queued
                # takeover is consumed. Always acknowledge its fast-path flag.
                if kind == "hotkey":
                    self._last_user = now
                    changed = self._set_locked("user") or changed
                    self._fast_takeover = False
                elif kind in ("key", "point", "raw") and self._state in ("ready", "user"):
                    self._last_user = now
                    changed = self._set_locked("user") or changed
                elif kind == "raw" and self._state == "ai":
                    device, dx, dy = event[1:4]
                    stamp = event[4] if len(event) > 4 else now
                    if (dx or dy) and stamp >= self._motion_since:
                        if device != self._raw_device or stamp - self._last_move >= 0.5:
                            self._raw_distance = 0.0
                        self._raw_device = device
                        self._last_move = stamp
                        # Sum path length, not signed displacement. Keep motion
                        # in native device units; hook coordinates include AI
                        # cursor movement and must not contribute a second time.
                        self._raw_distance += math.hypot(dx, dy)
                        if self._raw_distance >= self.mouse_takeover_units:
                            self._last_user = now
                            changed = self._set_locked("user") or changed
            result = self._snapshot_locked(now)
        if changed:
            self._notify(result)

    def _install_hooks(self, instance) -> None:
        mouse = _user32.SetWindowsHookExW(14, self._mouse_callback, instance, 0)
        key = _user32.SetWindowsHookExW(13, self._key_callback, instance, 0)
        if not mouse or not key:
            if mouse:
                _user32.UnhookWindowsHookEx(mouse)
            if key:
                _user32.UnhookWindowsHookEx(key)
            raise ctypes.WinError(ctypes.get_last_error())
        old_mouse, old_key = self._mouse_hook, self._key_hook
        self._mouse_hook, self._key_hook = mouse, key
        for old in (old_mouse, old_key):
            if old:
                _user32.UnhookWindowsHookEx(old)

    def _run(self) -> None:
        # Keep the Win32 message pump alongside its raw-input structures.
        run_input_monitor(self)

    def _watch(self) -> None:
        run_control_worker(self, _interactive_desktop)


_controller = ControlCoordinator()


def get_controller() -> ControlCoordinator:
    return _controller
