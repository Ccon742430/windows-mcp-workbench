"""有时间和次数上限的前台视觉反馈控制。只有持有当前调用的线程可以输入。"""

import asyncio
import math
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from time import perf_counter, sleep
from typing import Annotated, Literal

import win32gui
import win32process
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from windows_mcp import uia
from windows_mcp.desktop import control_overlay, flash_overlay
from windows_mcp.desktop.control import ControlBlocked
from windows_mcp.desktop.control_context import current_token, get_step_count
from windows_mcp.tools import input_sequence as seq
from windows_mcp.tools.control_notifications import ControlToolGate

_RECT = Annotated[list[StrictInt], Field(min_length=4, max_length=4)]
_MAX_AGE = 0.100
_CAPTURE_SLOT = threading.BoundedSemaphore(1)


class Rule(BaseModel):
    """屏幕坐标使用左闭右开、上闭下开的物理像素范围。规则从上到下排列。"""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=48)
    region: _RECT
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    change: StrictBool = False
    template: _RECT | None = None
    tolerance: StrictInt = Field(default=16, ge=0, le=100)
    min_pixels: StrictInt = Field(default=8, ge=1, le=1_000_000)
    min_score: float = Field(default=0.94, ge=0.5, le=1)
    action: Literal["hold", "tap", "click", "stop", "signal", "done"] = "stop"
    requires: list[str] = Field(default_factory=list, max_length=7)
    keys: list[str] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def validate_rule(self):
        if sum((bool(self.color), self.change, bool(self.template))) != 1:
            raise ValueError("Choose exactly one of color, change=true, or template.")
        if bool(self.keys) != (self.action in ("hold", "tap")):
            raise ValueError("Only hold and tap require keys.")
        if self.requires and self.action != "click":
            raise ValueError("Only a click can require signals.")
        if self.change and self.action in ("click", "signal", "done"):
            raise ValueError("Use a unique color or template for clicks, signals and done.")
        x, y, r, b = self.region
        if x >= r or y >= b:
            raise ValueError("Use [left,top,right,bottom] with positive width and height.")
        if self.template:
            a, c, d, e = self.template
            if not (3 <= d - a <= r - x and 3 <= e - c <= b - y):
                raise ValueError("Template must be at least 3x3 and fit in the search region.")
            if max(a, x) < min(d, r) and max(y, c) < min(b, e):
                raise ValueError(
                    "Keep the template outside its search region to avoid self-matches."
                )
        elif self.min_pixels > (r - x) * (b - y):
            raise ValueError("min_pixels is larger than the region.")
        return self


class Target:
    """只在同一个前台窗口内采样。检查窗口身份、几何范围、采样点和最终操作点。"""

    def __init__(self, hwnd, rules):
        self.hwnd = hwnd or win32gui.GetForegroundWindow()
        if not self.hwnd or self.hwnd != win32gui.GetForegroundWindow():
            raise ToolError("The requested foreground window is not active.")
        self.identity = win32process.GetWindowThreadProcessId(self.hwnd)
        self.rect = win32gui.GetWindowRect(self.hwnd)
        rects = [rect for rule in rules for rect in (rule.region, rule.template) if rect]
        left, top, right, bottom = zip(*rects)
        x, y, r, b = self.bounds = min(left), min(top), max(right), max(bottom)
        if (r - x) * (b - y) > 1_000_000:
            raise ToolError("Keep the combined bounding rectangle within one million pixels.")

        def contains(rect):
            x0, y0, x1, y1 = rect
            return x0 <= x and y0 <= y and r <= x1 and b <= y1

        if not any(map(contains, control_overlay._monitor_rects())):
            raise ToolError("All regions must be on one monitor, in desktop pixels.")
        if not contains(self.rect):
            raise ToolError("All regions must be inside the foreground window.")
        self.probes = {
            point
            for x0, y0, x1, y1 in rects
            for point in (
                (x0, y0),
                (x1 - 1, y0),
                (x0, y1 - 1),
                (x1 - 1, y1 - 1),
                ((x0 + x1) // 2, (y0 + y1) // 2),
            )
        }
        self.check(probes=True)

    def check(self, *, probes=False):
        if (
            win32gui.GetForegroundWindow() != self.hwnd
            or win32process.GetWindowThreadProcessId(self.hwnd) != self.identity
            or win32gui.GetWindowRect(self.hwnd) != self.rect
        ):
            raise ToolError("Foreground window changed, moved or resized. Check progress.")
        if not control_overlay.can_sample_visible():
            raise ToolError("Cannot exclude the control indicator from continuous capture.")
        if probes:
            for point in self.probes:
                seq._check_point(self.hwnd, point)


@dataclass(frozen=True)
class Sample:
    number: int
    start: float
    captured: float
    detected: float
    results: list


def _sample(target, rules, interval, stop, emit):
    # 线程只做读取，绝不调用输入接口。首帧基准与后续检测共享这块位图。
    try:
        from windows_mcp.desktop.visual_sensor import Detector, open_region
    except ImportError as exc:
        raise ToolError(
            "VisualLoop requires NumPy and OpenCV. Install the vision extra in the server environment."
        ) from exc
    if stop.is_set():
        return
    if not flash_overlay.cancel_active_flash():
        raise ToolError("Wait for the previous highlight to close.")
    detectors = [Detector(rule, target.bounds) for rule in rules]
    with open_region(target.bounds) as grab:
        number = 0
        while not stop.is_set():
            target.check(probes=True)
            start = perf_counter()
            pixels = grab()
            captured = perf_counter()
            if stop.is_set():
                break
            results = [detector.read(pixels) for detector in detectors]
            number += 1
            emit(Sample(number, start, captured, perf_counter(), results))
            # Windows 上 Event.wait(0.008) 常被取整到约 16 ms。只在采样线程用高精度等待，
            # 不忙等、不改系统时钟分辨率，取图本身已超过预算时直接读取下一帧。
            remaining = start + interval - perf_counter()
            if remaining > 0 and not stop.is_set():
                sleep(remaining)


@contextmanager
def _stream(target, rules, interval, deadline, guarded=None):
    """队列只保留最新的判断。取消或采样超时后工作线程无法继续操作桌面。"""
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue(maxsize=1)
    stop = threading.Event()

    def publish(item):
        if not stop.is_set():
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(item)
            # 一闪而过的报错也必须结束本次有序操作，不能被后到的新画面冲掉。
            if guarded and isinstance(item, Sample) and guarded.stop_reason(item):
                stop.set()

    def emit(item):
        if perf_counter() >= deadline:
            stop.set()
        if not stop.is_set():
            loop.call_soon_threadsafe(publish, item)

    def worker():
        try:
            # 驱动停滞后不叠加新的采样线程。正常收尾只需等上一帧读完。
            if not _CAPTURE_SLOT.acquire(timeout=_MAX_AGE):
                raise ToolError("The previous capture is still closing. No new input was sent.")
            try:
                if not stop.is_set() and perf_counter() < deadline:
                    _sample(target, rules, interval, stop, emit)
            finally:
                _CAPTURE_SLOT.release()
        except Exception as exc:
            if not stop.is_set():
                emit(exc)

    thread = threading.Thread(target=worker, name="windows-mcp-vision", daemon=True)
    thread.start()
    try:
        yield queue
    finally:
        stop.set()


class GuardedClicks:
    """有条件的点击按顺序各执行一次。松开后重新积累证据，最后只观察效果。"""

    def __init__(self, rules, confirm, max_actions, acting):
        self.rules = rules
        self.acting = acting
        self.confirm = confirm
        self.clicks = [i for i, r in enumerate(rules) if r.action == "click"]
        signals = {r.name: i for i, r in enumerate(rules) if r.action == "signal"}
        self.stops = [i for i, r in enumerate(rules) if r.action == "stop"]
        self.done = [i for i, r in enumerate(rules) if r.action == "done"]
        if not self.clicks or len(self.clicks) > max_actions or any(
            r.action in ("hold", "tap") for r in rules
        ):
            raise ToolError("Use only guarded clicks within max_actions, signals, stop and done.")
        self.needs = []
        for i in self.clicks:
            names = rules[i].requires
            if not names or len(set(names)) != len(names) or not set(names) <= signals.keys():
                raise ToolError(f"Click {rules[i].name} requires distinct, named signal rules.")
            needs = {signals[name] for name in names}
            if self.needs and needs <= self.needs[-1]:
                raise ToolError(f"Click {rules[i].name} needs a new post-release signal.")
            self.needs.append(needs)
        if not set.intersection(*self.needs):
            raise ToolError("Repeat the same layout signal in every guarded click.")
        self.step = 0
        self.reason = None
        self.verified = False
        self.pending = []
        self.streak = 0
        self.last = None

    def stable(self, sample, index, signals=()):
        # 信号或落点改变、跳帧、换步都不能继承上一帧的命中次数。
        key = (index, sample.results[index][1], tuple(sample.results[i][1] for i in sorted(signals)))
        self.streak = self.streak + 1 if self.last == (sample.number - 1, key) else 1
        self.last = (sample.number, key)
        return self.streak >= self.confirm

    def stop_reason(self, sample):
        for i in self.stops:
            if sample.results[i][1] is not None:
                return "matched:" + self.rules[i].name
        return None

    def choose(self, sample):
        self.pending = []
        present = {i for i, result in enumerate(sample.results) if result[1] is not None}
        ambiguous = {i for i, result in enumerate(sample.results) if result[3]}
        # 同帧错误优先，不能等错误持续到第二帧才拦下点击。
        self.reason = self.stop_reason(sample)
        if self.reason:
            return None
        if ambiguous:
            self.reason = "ambiguous:" + self.rules[min(ambiguous)].name
            return None
        complete = self.step == len(self.clicks)
        for i in self.done:
            if i in present:
                if not complete:
                    self.reason = "already_visible:" + self.rules[i].name
                elif self.stable(sample, i):
                    self.verified = True
                    self.reason = "matched:" + self.rules[i].name
                return None
        if complete:
            if not self.done and not self.stops:
                self.reason = "sent_unverified" if self.acting else "simulated"
            return None
        click = self.clicks[self.step]
        needs = self.needs[self.step]
        if self.step:
            # 相邻两步共同依赖的布局或轮次标志一旦丢失，本次委派立即失效。
            lost = (needs & self.needs[self.step - 1]) - present
            if lost:
                self.reason = "lost:" + self.rules[min(lost)].name
                return None
        self.pending = [self.rules[i].name for i in sorted((needs | {click}) - present)]
        if self.pending:
            if self.acting and self.step == 0:
                self.reason = "initial_missing"
            return None
        if self.step + 1 < len(self.clicks) and self.needs[self.step + 1] <= present:
            # 已选中时再点一次可能取消选择。让调用方核对当前状态，只提交剩余步骤。
            self.reason = "already_ready:" + self.rules[self.clicks[self.step + 1]].name
            return None
        if not self.stable(sample, click, needs):
            return None
        self.step += 1
        self.last = None
        return click


class Decisions:
    """按优先级选择一个动作。点按只响应新出现的信号，持续按键随每一帧变化。"""

    def __init__(self, rules, confirm, cooldown):
        self.rules, self.confirm, self.cooldown = rules, confirm, cooldown
        self.streak = [0] * len(rules)
        self.absent = [0] * len(rules)
        self.armed = [True] * len(rules)
        self.next_at = [0.0] * len(rules)
        self.stats = {rule.name: {"matched_frames": 0, "peak": 0} for rule in rules}

    def choose(self, sample, guarded=None):
        selected = None
        for i, (value, point, rgb, ambiguous) in enumerate(sample.results):
            rule = self.rules[i]
            stats = self.stats[rule.name]
            stats["peak"] = max(value, stats["peak"])
            stats["center_rgb"] = rgb
            if point is not None:
                stats["matched_frames"] += 1
                stats["last_point"] = point
            elif ambiguous:
                stats["ambiguous_frames"] = stats.get("ambiguous_frames", 0) + 1
            if guarded:
                continue
            if point is None:
                self.streak[i] = 0
                if ambiguous:
                    # 多个候选并不表示原目标消失，不能因此再次触发同一次点击。
                    self.absent[i] = 0
                    continue
                self.absent[i] += 1
                if self.absent[i] >= self.confirm:
                    self.armed[i] = True
                continue
            self.absent[i] = 0
            self.streak[i] += 1
            if self.streak[i] < self.confirm:
                continue
            if rule.action in ("click", "tap"):
                if not self.armed[i]:
                    continue
                # 被高优先级规则覆盖的瞬时信号不能留到之后补发。
                self.armed[i] = False
                if sample.start < self.next_at[i]:
                    continue
            if selected is None:
                selected = i
                self.next_at[i] = sample.start + self.cooldown
        return guarded.choose(sample) if guarded else selected


def _timings(values):
    if not values:
        return {}
    ordered = sorted(values)
    return {
        key: round(1000 * ordered[math.ceil(len(values) * p) - 1], 2)
        for key, p in (("p50", 0.5), ("p95", 0.95))
    }


async def _run(
    rules, mode, hwnd, duration_ms, confirm, cooldown_ms, max_actions, interval_ms, tap_ms
):
    acting = mode == "act"
    owner = seq.get_controller()
    if acting and not hwnd:
        raise ToolError("Use observe first, then pass its foreground hwnd to act.")
    if acting and owner.enabled and current_token.get() is None:
        raise ToolError("VisualLoop act requires the desktop control gate.")
    if len({rule.name for rule in rules}) != len(rules):
        raise ToolError("Rule names must be unique.")
    guarded = None
    if any(r.requires or r.action in ("signal", "done") for r in rules):
        guarded = GuardedClicks(rules, confirm, max_actions, acting)
    target = Target(hwnd, rules)
    frames = [
        seq.Frame(keys=r.keys, buttons=["left"] if r.action == "click" else [], ms=tap_ms)
        for r in rules
    ]
    plan, events = seq._prepare(frames)
    decisions = Decisions(rules, confirm, cooldown_ms / 1000)
    captures, detection, dispatch, log = [], [], [], []
    started = perf_counter()
    deadline = started + duration_ms / 1000
    # 第一次导入图像库会有一次性开销。按键期间若收不到新帧，最多等待 100 毫秒。
    fresh_until = started + 1
    holding = None
    click_point = None
    released_at = 0.0
    last_frame = 0
    reason = "duration"

    def guard():
        target.check(probes=True)
        seq._check(owner, target.hwnd)
        # 游戏可能在移动结束后立即将指针拉回窗口中心。发出按下事件前再核对一次。
        if click_point is not None and uia.GetCursorPos() != click_point:
            raise ToolError("Pointer left the matched point. Click cancelled.")
        if perf_counter() >= min(deadline, fresh_until):
            raise ToolError("Decision expired before input. Check progress before retrying.")

    inputs = (
        seq.held_inputs(owner, target.hwnd, events, before_press=guard) if acting else nullcontext()
    )
    with _stream(target, rules, interval_ms / 1000, deadline, guarded) as queue, inputs as transition:
        while True:
            # 严格策略也可能为只看画面的调用分配租期。无令牌时检查本身为空操作。
            owner.checkpoint_current()
            if holding is not None:
                target.check()
            now = perf_counter()
            if now >= deadline:
                break
            if now >= fresh_until:
                raise ToolError("No fresh frame. Stopped and released inputs. Check progress.")
            try:
                # 即使驱动短暂停滞也要及时响应接管。
                poll = 0.008 if holding is not None else 0.020
                async with asyncio.timeout(min(poll, deadline - now, fresh_until - now)):
                    sample = await queue.get()
            except TimeoutError:
                continue
            if isinstance(sample, Exception):
                raise sample
            if sample.start < released_at:
                # 按住期间的画面只能叫停，不能作为选中或成功的证据。
                if guarded and (error := guarded.stop_reason(sample)):
                    reason = error
                    break
                continue
            owner.checkpoint_current()
            target.check()
            now = perf_counter()
            if now >= deadline:
                break
            if now >= min(fresh_until, sample.start + _MAX_AGE):
                raise ToolError(
                    "Stale frame discarded. Stopped and released inputs. Check progress."
                )
            fresh_until = sample.start + _MAX_AGE
            captures.append(sample.captured - sample.start)
            detection.append(sample.detected - sample.captured)
            if last_frame and sample.number != last_frame + 1:
                decisions.streak = [0] * len(rules)
                decisions.absent = [0] * len(rules)
                # 跳帧不为新动作积累证据。已确认的按住动作若仍被最新帧命中则保持。
                if holding is not None:
                    decisions.streak[holding] = confirm
            last_frame = sample.number
            choice = decisions.choose(sample, guarded)
            if guarded and guarded.reason:
                reason = guarded.reason
                break
            if choice is not None:
                point = sample.results[choice][1]
                seq._check_point(target.hwnd, point)
            if choice == holding:
                continue
            if holding is not None:
                if len(log) == max_actions:
                    reason = "action_limit"
                    break
                # 方向变化时保留共同按住的键，例如从 W+左 切到 W+右。
                if acting and (choice is None or rules[choice].action != "hold"):
                    transition([])
                holding = None
            if choice is None:
                continue
            rule = rules[choice]
            if rule.action == "stop":
                reason = "matched:" + rule.name
                break
            if acting:
                guard()
                if rule.action == "click":
                    if not uia.SetCursorPos(*point):
                        raise ToolError("Windows rejected the pointer move.")
                    owner.record_step_current()
                    if uia.GetCursorPos() != point:
                        raise ToolError("Pointer did not reach the match. Click cancelled.")
                    click_point = point
                transition(plan[choice][1])
            sent = perf_counter()
            if acting:
                dispatch.append(sent - sample.start)
            log.append({"rule": rule.name, "at_ms": round(1000 * (sent - started)), "point": point})
            if guarded and released_at:
                log[-1]["since_release_ms"] = round(1000 * (sent - released_at), 2)
            if rule.action == "hold":
                holding = choice
                continue
            # 短按只在这段时间内保持。采样线程继续更新最新结果，不积压中间动作。
            end = min(sent + tap_ms / 1000, deadline, fresh_until)
            while (remaining := end - perf_counter()) > 0:
                if acting:
                    seq._check(owner, target.hwnd, pointer=rule.action == "click")
                    if click_point is not None and uia.GetCursorPos() != click_point:
                        raise ToolError(
                            "Pointer moved during click. Check progress before retrying."
                        )
                else:
                    owner.checkpoint_current()
                await asyncio.sleep(min(0.008, remaining))
            if acting:
                transition([])
                click_point = None
            # 下一步必须看到松开之后的画面，避免用按下时临时出现的菜单下达新动作。
            released_at = perf_counter()
            fresh_until = released_at + _MAX_AGE
            if not guarded and len(log) == max_actions:
                reason = "action_limit"
                break
    if not captures:
        raise ToolError("No frame arrived within the time budget. No input was sent.")
    result = {
        "mode": mode,
        "hwnd": target.hwnd,
        "reason": reason,
        "elapsed_ms": round(1000 * (perf_counter() - started)),
        "frames": len(captures),
        "skipped": last_frame - len(captures),
        "capture_ms": _timings(captures),
        "detect_ms": _timings(detection),
        "sample_start_to_input_ms": _timings(dispatch),
        "inputs": len(log) if acting else 0,
        "events": log,
        "rules": decisions.stats,
    }
    if guarded:
        result["verified"] = acting and guarded.verified
        result["missing"] = guarded.pending
        # 即使刚松开就到达时限，也要说明停在哪一步，不能把空的缺失清单当作成功。
        if guarded.step < len(guarded.clicks):
            result["next_click"] = rules[guarded.clicks[guarded.step]].name
        if acting and reason == "duration" and log:
            result["reason"] = "sent_unverified" if len(log) == len(guarded.clicks) else "partial"
    return result


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="VisualLoop",
        description=(
            "React to changes inside one visible foreground window locally, for up to 30 seconds. "
            "Default observe simulates rules without input and returns hwnd, center_rgb, matches "
            "and timings. Use mode=act with that hwnd only after checking the cues and actions. "
            "Each named rule uses region=[left,top,right,bottom] in absolute desktop pixels, "
            "right/bottom exclusive. Choose color='#RRGGBB' (largest connected patch), change=true "
            "(against first frame), or template=[l,t,r,b] (textured first-frame icon elsewhere "
            "in the same window). Default tolerance=16 per channel, min_pixels=8, min_score=0.94. "
            "For select then confirm, declare action=signal markers. Use requires=['layout'] on "
            "select and requires=['layout','selected'] on confirm. These guarded clicks "
            "run in order, once each. All required signals and the enabled target must be unique "
            "in one frame. Guarded act must match from frame one. Repeat a layout signal across "
            "all steps and require a new post-release marker per step (default confirm=2). "
            "Use stop for errors and done for positive evidence after the last release. Only "
            "verified=true confirms the effect. Otherwise inspect progress and never replay. "
            "Without these options the first eligible rule wins. action=hold keeps keys down. tap presses keys "
            "once per appearance. click left-clicks a unique color/icon match once per appearance. "
            "stop (default) ends on a match. Example rules: "
            '[{"name":"left","region":[200,200,350,300],"color":"#00FF00","action":"hold","keys":["Left"]},'
            '{"name":"right","region":[350,200,500,300],"color":"#00FF00","action":"hold","keys":["Right"]}]. '
            "Set confirm=2 to filter flashes. Timing is best effort. Stops on lost focus, stale "
            "frames or user takeover. Check partial effects before retrying."
        ),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False),
    )
    async def visual_loop(
        rules: Annotated[list[Rule], Field(min_length=1, max_length=8)],
        mode: Literal["observe", "act"] = "observe",
        hwnd: Annotated[StrictInt, Field(gt=0)] | None = None,
        duration_ms: Annotated[StrictInt, Field(ge=100, le=30000)] = 1500,
        confirm: Annotated[StrictInt, Field(ge=1, le=5)] | None = None,
        cooldown_ms: Annotated[StrictInt, Field(ge=0, le=5000)] = 150,
        max_actions: Annotated[StrictInt, Field(ge=1, le=128)] = 8,
        interval_ms: Annotated[StrictInt, Field(ge=8, le=50)] = 8,
        tap_ms: Annotated[StrictInt, Field(ge=8, le=60)] = 32,
    ) -> dict:
        if await mcp.get_tool("Screenshot") is None:
            raise ToolError("Screenshot is unavailable. No sampling was started.")
        if mode == "act" and await mcp.get_tool("InputSequence") is None:
            raise ToolError("InputSequence is unavailable. No input was started.")
        if confirm is None:
            confirm = 2 if any(r.requires for r in rules) else 1
        try:
            return await _run(
                rules, mode, hwnd, duration_ms, confirm, cooldown_ms, max_actions, interval_ms, tap_ms
            )
        except ControlBlocked as exc:
            raise ControlToolGate._blocked(exc) from exc
        except Exception as exc:
            if mode == "act" and get_step_count():
                raise ToolError(f"{exc} {seq._NO_REPLAY}") from exc
            raise
