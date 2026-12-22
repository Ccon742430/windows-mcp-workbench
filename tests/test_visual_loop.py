"""用自制像素帧、真实控制器和截获的 Win32 输入验证闭环，不接触实际桌面。"""

import asyncio
import threading
from contextlib import contextmanager
from time import perf_counter
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from windows_mcp import uia
from windows_mcp.desktop.control import ControlCoordinator
from windows_mcp.tools import input_sequence as seq, visual_loop as visual
from windows_mcp.tools.control_notifications import ControlNotifier, ControlToolGate

np = pytest.importorskip("numpy")
sensor = pytest.importorskip("windows_mcp.desktop.visual_sensor", exc_type=ImportError)
AREA = [80, 120, 120, 140]
RED = dict(name="red", region=AREA, color="#FF0000", action="hold", keys=["W"])
GREEN = dict(name="green", region=AREA, color="#00FF00", action="hold", keys=["W", "Left"])
CLICK = dict(RED, action="click", keys=[])
END = dict(name="end", region=AREA, color="#0000FF")


def picture(color=""):
    image = np.zeros((20, 40, 4), dtype=np.uint8)
    if color:
        image[5:14, 12:23, {"blue": 0, "green": 1, "red": 2}[color]] = 255
    return image


@pytest.fixture
def rig(monkeypatch):
    owner = ControlCoordinator()
    owner._state = "ready"
    data = SimpleNamespace(
        owner=owner,
        hwnd=24,
        hit=24,
        rect=(60, 100, 300, 350),
        events=[],
        xy=(0, 0),
        grabs=0,
        frame=lambda: picture("red"),
    )

    def send(item):
        if item.type == 1:
            key = item.union.ki
            data.events.append((key.wScan, key.dwFlags))
        else:
            data.events.append(("mouse", item.union.mi.dwFlags))
        return 1

    def move(x, y):
        data.xy = (x, y)
        return True

    @contextmanager
    def region(bounds):
        assert tuple(bounds) == tuple(AREA)

        def grab():
            data.grabs += 1
            return data.frame()

        yield grab

    monkeypatch.setattr(seq, "get_controller", lambda: owner)
    monkeypatch.setattr(seq.win32gui, "GetForegroundWindow", lambda: data.hwnd)
    monkeypatch.setattr(seq.win32gui, "WindowFromPoint", lambda pos: data.hit)
    monkeypatch.setattr(seq.win32gui, "GetAncestor", lambda h, mode: h)
    monkeypatch.setattr(seq.win32gui, "GetWindowRect", lambda h: data.rect)
    monkeypatch.setattr(visual.win32process, "GetWindowThreadProcessId", lambda h: (3, 4))
    monkeypatch.setattr(visual.control_overlay, "_monitor_rects", lambda: [(0, 0, 1024, 768)])
    monkeypatch.setattr(visual.flash_overlay, "cancel_active_flash", lambda: True)
    monkeypatch.setattr(sensor, "open_region", region)
    monkeypatch.setattr(uia, "GetCursorPos", lambda: data.xy)
    monkeypatch.setattr(uia, "SetCursorPos", move)
    monkeypatch.setattr(uia, "SendInput", send)

    def app(shot=True, inputs=True):
        mcp = FastMCP("visual-test")
        mcp.add_middleware(
            ControlToolGate(owner, ControlNotifier(owner), observation_tools={"Screenshot"})
        )
        if shot:

            @mcp.tool(name="Screenshot")
            def screenshot():
                raise AssertionError("must not nest a screenshot tool")

        if inputs:
            seq.register(mcp, get_desktop=None, get_analytics=None)
        visual.register(mcp, get_desktop=None, get_analytics=None)
        return mcp

    data.app = app
    yield data
    assert not owner.input_ledger.pending() and owner._active_calls == 0


async def run(rig, rules, **overrides):
    params = dict(rules=rules, hwnd=24, mode="act", duration_ms=200)
    params.update(overrides)
    async with Client(rig.app()) as client:
        return (await client.call_tool("VisualLoop", params)).data


def test_color_absolute_point_must_be_a_real_pixel():
    image = picture("red")
    image[7:12, 14:21] = 0
    detector = sensor.Detector(visual.Rule(**CLICK), AREA)
    count, (x, y), _, ambiguous = detector.read(image)
    assert count == 64 and not ambiguous
    assert image[y - 120, x - 80, 2] == 255
    image[:3, :3, 2] = 250
    count, point, _, ambiguous = detector.read(image)
    assert count == 64 and point is None and ambiguous


def test_change_baseline_survives_reused_buffer_and_ignores_alpha():
    detector = sensor.Detector(visual.Rule(name="diff", region=AREA, change=True), AREA)
    pixels = picture()
    assert detector.read(pixels)[0] == 0
    pixels[..., 3] = 255
    pixels[..., 1] = 16
    assert detector.read(pixels)[0] == 0
    pixels[:2, :4, 0] = 17
    assert detector.read(pixels)[:2] == (8, (100, 130))


def test_first_frame_icon_is_copied_and_duplicate_matches_do_not_click():
    rule = visual.Rule(
        name="icon", region=[90, 120, 120, 140], template=[80, 120, 86, 126], action="click"
    )
    detector = sensor.Detector(rule, AREA)
    pixels = picture()
    with pytest.raises(ToolError, match="texture"):
        detector.read(pixels)
    detector = sensor.Detector(rule, AREA)
    pixels[:6, :6] = icon = np.random.default_rng(1).integers(0, 255, (6, 6, 4), dtype=np.uint8)
    assert detector.read(pixels)[1] is None
    pixels[:6, :6] = 0
    pixels[3:9, 20:26] = icon
    assert detector.read(pixels)[1] == (103, 126)
    pixels[12:18, 31:37] = icon
    assert detector.read(pixels)[1:] == (None, "#000000", True)


def test_ambiguous_is_not_absent_and_debounce():
    rule = visual.Rule(**CLICK)
    decisions = visual.Decisions([rule], 2, 0)
    detector = sensor.Detector(rule, AREA)
    red, blank, ambiguous = picture("red"), picture(), picture("red")
    ambiguous[:3, :3, 2] = 255
    sequence = [red, blank, red, red, ambiguous, ambiguous, red, red, blank, blank, red, red]
    actual = []
    for i, frame in enumerate(sequence):
        sample = visual.Sample(i, i, i, i, [detector.read(frame)])
        if decisions.choose(sample) is not None:
            actual.append(i)
    assert actual == [3, 11]


async def test_default_observe_during_user_control_is_serial_and_never_acts(rig):
    rig.owner._state = "user"
    rig.owner._last_user = perf_counter()
    async with Client(rig.app(inputs=False)) as client:
        result = await client.call_tool("VisualLoop", dict(rules=[RED], duration_ms=140))
    data = result.data
    assert data["mode"] == "observe" and data["hwnd"] == 24 and data["inputs"] == 0
    assert len(data["events"]) == 1 and data["rules"]["red"]["matched_frames"] >= 2
    assert data["rules"]["red"]["center_rgb"] == "#FF0000"
    assert not rig.events and rig.owner._state == "user"


async def test_hold_switch_keep_common_keys_then_release_and_stop(rig):
    def frame():
        if not rig.events:
            return picture("red")
        if len(rig.events) < 2:
            # 等转向目标连续两帧确认时，原来的前进信号仍然存在。
            image = picture("green")
            image[2:6, 2:6, 2] = 255
            return image
        if len(rig.events) < 4:
            return picture()
        return picture("blue")

    rig.frame = frame
    result = await run(rig, [GREEN, RED, END], confirm=2, duration_ms=750)
    assert result["reason"] == "matched:end" and result["inputs"] == 2
    assert [e["rule"] for e in result["events"]] == ["red", "green"]
    assert rig.events == [(17, 8), (75, 9), (75, 11), (17, 10)]


async def test_click_uses_match_and_never_repeats_persistent_signal(rig):
    result = await run(rig, [CLICK], cooldown_ms=0)
    assert result["inputs"] == 1 and rig.xy == (97, 129)
    assert rig.events == [("mouse", 2), ("mouse", 4)]


async def test_do_not_trigger_from_transient_pressed_menu(rig):
    rig.frame = lambda: picture("green" if len(rig.events) == 1 else "red")
    result = await run(rig, [dict(RED, action="tap"), GREEN], tap_ms=46, cooldown_ms=0)
    assert result["inputs"] == 1 and rig.events == [(17, 8), (17, 10)]


@pytest.mark.parametrize(
    "args",
    [
        {"hwnd": None},
        {"hwnd": 999},
        {"rules": [RED, dict(GREEN, keys=["Unknown"])]},
        {"rules": [RED, RED]},
        {"rules": [dict(RED, change=True)]},
        {"rules": [dict(CLICK, keys=["W"])]},
        {"rules": [dict(RED, region=[1, 2, 3, 50])]},
        {"rules": [dict(RED, region=[0, 0, 1500, 1000])]},
        {"duration_ms": 30001},
        {"max_actions": 129},
        {"mode": "unrecognized"},
        {"max_actions": 0},
        {"confirm": True},
    ],
)
async def test_prevalidate_all_before_input(rig, args):
    params = dict(mode="act", hwnd=24, rules=[RED])
    params.update(args)
    async with Client(rig.app()) as client:
        result = await client.call_tool("VisualLoop", params, raise_on_error=False)
    assert result.is_error and not rig.events and not rig.grabs


@pytest.mark.parametrize("shot,inputs", [(True, False), (False, True)])
async def test_dependency_filters(rig, shot, inputs):
    async with Client(rig.app(shot, inputs)) as client:
        result = await client.call_tool(
            "VisualLoop", dict(mode="act", hwnd=24, rules=[RED]), raise_on_error=False
        )
    assert result.is_error and not rig.events and not rig.grabs


async def guarded(rig):
    gate = ControlToolGate(rig.owner, SimpleNamespace(remember=lambda _: None))
    ctx = SimpleNamespace(message=SimpleNamespace(name="VisualLoop", arguments={"mode": "act"}))

    async def call(_):
        return await visual._run([visual.Rule(**RED)], "act", 24, 1000, 1, 100, 4, 8, 30)

    return await gate.on_call_tool(ctx, call)


@pytest.mark.parametrize("reason", ["takeover", "focus", "resize", "cancel", "stall"])
async def test_interrupt_even_when_driver_is_stuck(rig, reason):
    resume = threading.Event()
    blocked = threading.Event()
    finished = threading.Event()

    def frame():
        if rig.events:
            blocked.set()
            resume.wait(2)
            finished.set()
        return picture("red")

    rig.frame = frame
    task = asyncio.create_task(guarded(rig))
    try:
        assert await asyncio.to_thread(blocked.wait, 1)
        assert rig.events == [(17, 8)]
        if reason == "takeover":
            rig.owner._last_physical_event = perf_counter()
        if reason == "focus":
            rig.hwnd = 25
        if reason == "resize":
            rig.rect = (60, 100, 300, 351)
        if reason == "cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if reason == "cancel" else ToolError) as exc:
            await asyncio.wait_for(task, 0.5)
        if reason == "takeover":
            assert "CONTROL_PREEMPTED" in str(exc.value) and rig.owner._state == "user"
        if reason in ("focus", "resize"):
            assert "Foreground" in str(exc.value)
        if reason == "stall":
            assert "fresh frame" in str(exc.value)
        assert rig.events == [(17, 8), (17, 10)]
    finally:
        resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert await asyncio.to_thread(finished.wait, 1)
    await asyncio.sleep(0.025)
    assert rig.events == [(17, 8), (17, 10)]
    assert rig.owner._reactive_stamp is None


async def test_stale_first_frame_never_reaches_input(rig, monkeypatch):
    def stale(target, rules, interval, stop, emit):
        old = perf_counter() - 0.15
        emit(visual.Sample(1, old, old, old, [(90, (90, 130), "#FF0000", False)]))

    monkeypatch.setattr(visual, "_sample", stale)
    with pytest.raises(ToolError, match="Stale"):
        await guarded(rig)
    assert not rig.events


async def test_cannot_click_an_obscured_match_or_a_missed_pointer(rig, monkeypatch):
    monkeypatch.setattr(seq.win32gui, "WindowFromPoint", lambda xy: 25 if xy == (97, 129) else 24)
    with pytest.raises(ToolError, match="outside"):
        await run(rig, [CLICK])
    assert not rig.events and rig.xy == (0, 0)
    monkeypatch.setattr(seq.win32gui, "WindowFromPoint", lambda xy: 24)
    monkeypatch.setattr(uia, "SetCursorPos", lambda x, y: True)
    with pytest.raises(ToolError, match="reach"):
        await run(rig, [CLICK])
    assert not rig.events


async def test_action_limit_honors_hold_and_releases(rig):
    rig.frame = lambda: picture("red" if not rig.events else "green")
    result = await run(rig, [RED, GREEN], max_actions=1)
    assert result["reason"] == "action_limit"
    assert rig.events == [(17, 8), (17, 10)]


async def test_does_not_hide_or_act_on_own_indicator(rig, monkeypatch):
    monkeypatch.setattr(visual.control_overlay, "can_sample_visible", lambda: False)
    with pytest.raises(ToolError, match="indicator"):
        await guarded(rig)
    assert not rig.events and not rig.grabs


@pytest.mark.parametrize("reason", ["physical", "unresponsive"])
def test_watchdog_releases_without_waiting_for_next_frame(rig, reason):
    owner = rig.owner
    token = owner.begin_call("VisualLoop")
    try:
        owner.checkpoint(token)
        owner.input_ledger.press(
            "key:87",
            lambda: rig.events.append("down"),
            lambda: rig.events.append("up"),
            lambda: False,
        )
        assert owner._reactive_due > 0
        if reason == "physical":
            owner._last_physical_event = perf_counter()
        else:
            owner._reactive_due = perf_counter() - 0.1
        owner._handle(("tick",))
        assert rig.events == ["down", "up"] and owner._state == "user"
        assert not owner._suppress and not owner.input_ledger.pending()
    finally:
        owner.end_call(token)
    assert owner._reactive_due == 0


async def test_latest_frame_replaces_backlog_instead_of_replaying_inputs(rig, monkeypatch):
    def producer(target, rules, interval, stop, emit):
        # 预先排入一张有目标的旧帧和一张目标消失的新帧。
        t = perf_counter()
        emit(visual.Sample(1, t, t, t, [(90, (90, 130), "#FF0000", False)]))
        emit(visual.Sample(2, t, t, t, [(0, None, "#000000", False)]))

    monkeypatch.setattr(visual, "_sample", producer)
    target = visual.Target(24, [visual.Rule(**RED)])
    with visual._stream(target, [], 0.008, perf_counter() + 1) as queue:
        await asyncio.sleep(0.045)
        assert queue.qsize() == 1 and queue.get_nowait().number == 2


async def test_user_cannot_lose_control_to_live_mode(rig):
    rig.owner._state = "user"
    rig.owner._last_user = perf_counter()
    with pytest.raises(ToolError, match="USER_CONTROL"):
        await run(rig, [RED])
    assert rig.owner._state == "user" and not rig.events and not rig.grabs


async def test_strict_observation_with_a_lease_keeps_watchdog_alive(rig):
    owner = rig.owner
    owner.policy = "strict"
    gate = ControlToolGate(owner, SimpleNamespace(remember=lambda _: None), observation_tools=())
    context = SimpleNamespace(message=SimpleNamespace(name="VisualLoop", arguments={}))

    async def preview(_):
        assert owner._state == "ai" and owner._reactive_due > 0
        return await visual._run([visual.Rule(**RED)], "observe", 24, 400, 1, 0, 4, 8, 30)

    task = asyncio.create_task(gate.on_call_tool(context, preview))
    while not task.done():
        await asyncio.sleep(0.025)
        owner._handle(("tick",))
    result = await task
    assert result["frames"] > 2 and rig.owner._state == "ai"
    assert result["inputs"] == 0 and not rig.events


async def test_pointer_warp_inside_same_window_cannot_redirect_click(rig, monkeypatch):
    positions = iter([(97, 129), (110, 125)])
    monkeypatch.setattr(uia, "GetCursorPos", lambda: next(positions, (110, 125)))
    with pytest.raises(ToolError, match="Pointer left"):
        await run(rig, [CLICK])
    assert not rig.events


# 上排为独立的状态色块，下排两个按钮同色，只能用区域区分。
_GUARDED_PATCHES = {
    "error": ([80, 120, 85, 125], "#FF0000"),
    "first": ([86, 120, 91, 125], "#00FF00"),
    "second": ([92, 120, 97, 125], "#00FF00"),
    "ready": ([98, 120, 103, 125], "#00FFFF"),
    "success": ([115, 120, 120, 125], "#0000FF"),
    "middle": ([96, 131, 105, 140], "#FFCC00"),
    "right": ([111, 131, 120, 140], "#FFCC00"),
}
_CLICK_PAIR = [("mouse", 2), ("mouse", 4)]


def _guarded_frame(*names, disabled=False):
    pixels = picture()
    for name in names:
        (x, y, r, b), color = _GUARDED_PATCHES[name]
        if disabled and name == "middle":
            color = "#777777"
        pixels[y - AREA[1] : b - AREA[1], x - AREA[0] : r - AREA[0], :3] = list(
            bytes.fromhex(color[1:])[::-1]
        )
    return pixels


def _guarded_rules(two_steps=False):
    def rule(name, action, *requires):
        region, color = _GUARDED_PATCHES[name]
        item = dict(name=name, region=region, color=color, action=action)
        if requires:
            item["requires"] = list(requires)
        return item

    if two_steps:
        clicks = [
            rule("middle", "click", "ready"),
            rule("right", "click", "ready", "first", "second"),
            rule("ready", "signal"),
        ]
    else:
        clicks = [rule("middle", "click", "first", "second")]
    # 把报错规则故意排在按钮之后，验证错误优先于点击。
    return clicks + [
        rule("first", "signal"),
        rule("second", "signal"),
        rule("error", "stop"),
        rule("success", "done"),
    ]


async def test_guarded_selected_pair_only_confirms_in_middle(rig):
    def frame():
        visible = ["first", "second", "middle", "right"]
        if len(rig.events) >= 2:
            visible.append("success")
        return _guarded_frame(*visible)

    rig.frame = frame
    result = await run(rig, _guarded_rules(), confirm=2, max_actions=1, duration_ms=650)
    assert result["reason"] == "matched:success" and result["inputs"] == 1
    assert [e["rule"] for e in result["events"]] == ["middle"]
    assert rig.xy == (100, 135) and rig.events == _CLICK_PAIR


@pytest.mark.parametrize("case", ["ready", "finished", "ambiguous", "same_guard", "unknown", "limit"])
async def test_guarded_refuses_stale_or_ambiguous_plan(rig, case):
    rules = _guarded_rules(True)
    if case in ("unknown", "same_guard", "limit"):
        if case != "limit":
            rules[1]["requires"] = ["absent" if case == "unknown" else "ready"]
        with pytest.raises(ToolError):
            await run(rig, rules, max_actions=1 if case == "limit" else 2)
        assert not rig.grabs and not rig.events
        return
    visible = ["ready", "middle", "right"]
    if case == "ready":
        visible += ["first", "second"]
    elif case == "finished":
        visible.append("success")
    else:
        # 同一信号区域有两个候选，不能把最大的一个当作唯一证据。
        rules[2] = dict(rules[2], region=[98, 120, 113, 125])
    pixels = _guarded_frame(*visible)
    if case == "ambiguous":
        pixels[:5, 28:33] = pixels[:5, 18:23]
    rig.frame = lambda: pixels
    result = await run(rig, rules)
    assert result["reason"] == {
        "ready": "already_ready:right", "finished": "already_visible:success",
        "ambiguous": "ambiguous:ready",
    }[case]
    assert not rig.events and not result["verified"]


@pytest.mark.parametrize("case", ["layout", "partial", "flash", "timeout"])
async def test_guarded_no_second_click_without_evidence(rig, case):
    rules = _guarded_rules(True)
    flashed = False

    def frame():
        nonlocal flashed
        if case == "flash" and len(rig.events) == 1 and not flashed:
            flashed = True
            return _guarded_frame("ready", "error")
        if len(rig.events) < 2:
            return _guarded_frame("ready", "middle", "right")
        visible = ["middle", "right", "first"]
        if case != "layout":
            visible.append("ready")
        if case != "partial":
            visible.append("second")
        return _guarded_frame(*visible)

    rig.frame = frame
    result = await run(rig, rules, duration_ms=330, tap_ms=50, max_actions=2)
    assert result["reason"] == {
        "layout": "lost:ready", "partial": "partial",
        "flash": "matched:error", "timeout": "sent_unverified",
    }[case]
    assert not result["verified"]
    assert rig.events == _CLICK_PAIR * (2 if case == "timeout" else 1)
    if case == "partial":
        assert result["missing"] == ["second"]


async def test_guarded_observe_never_clicks_or_claims_success(rig):
    rig.frame = lambda: _guarded_frame("ready", "middle", "right")
    # 预演要覆盖第二阶段采样，窗口给足冷启动和并行测试的调度余量。
    result = await run(rig, _guarded_rules(True), mode="observe", duration_ms=600)
    assert not rig.events and result["inputs"] == 0 and not result["verified"]
    assert [event["rule"] for event in result["events"]] == ["middle"]
    assert result["missing"] == ["first", "second"] and result["reason"] == "duration"
    assert result["next_click"] == "right"


async def test_guarded_requires_shared_layout_and_stable_signal(rig):
    rules = _guarded_rules(True)
    rules[1]["requires"].remove("ready")
    with pytest.raises(ToolError, match="layout"):
        await run(rig, rules)
    assert not rig.grabs and not rig.events

    def frame():
        pixels = _guarded_frame("ready", "middle", "right")
        if rig.grabs % 2:
            pixels[:5, 18:20] = 0
        else:
            pixels[:5, 21:23] = 0
        return pixels

    rig.frame = frame
    result = await run(rig, _guarded_rules(True), duration_ms=160)
    assert not rig.events and not result["verified"]
    assert result["rules"]["ready"]["matched_frames"] >= 2


async def test_guarded_preview_without_terminal_cue_is_only_simulated(rig):
    rules = [r for r in _guarded_rules() if r["action"] in ("signal", "click")]
    rules[0]["region"] = AREA
    rig.frame = lambda: _guarded_frame("first", "second", "middle")
    preview = await run(rig, rules, mode="observe", duration_ms=250)
    assert preview["reason"] == "simulated" and not preview["verified"]
    assert not rig.events and preview["inputs"] == 0


async def test_guarded_middle_then_right_requires_fresh_pair(rig, monkeypatch):
    after_release = 0
    pressed = []
    send = uia.SendInput

    def record(item):
        if item.type == 0 and item.union.mi.dwFlags == 2:
            pressed.append((rig.xy, after_release))
        return send(item)

    def frame():
        nonlocal after_release
        visible = ["ready", "middle", "right"]
        if len(rig.events) == 1:
            # 按下时短暂出现的完整标识不算松开后的选择结果。
            visible += ["first", "second"]
        elif len(rig.events) >= 2:
            after_release += 1
            visible.append("first")
            if after_release >= 3:
                visible.append("second")
        if len(rig.events) >= 4:
            visible.append("success")
        return _guarded_frame(*visible)

    monkeypatch.setattr(uia, "SendInput", record)
    rig.frame = frame
    result = await run(
        rig, _guarded_rules(True), confirm=2, cooldown_ms=0, max_actions=2, duration_ms=800
    )
    assert result["reason"] == "matched:success" and result["inputs"] == 2
    assert [e["rule"] for e in result["events"]] == ["middle", "right"]
    assert [point for point, _ in pressed] == [(100, 135), (115, 135)]
    assert pressed[1][1] >= 4 and rig.events == _CLICK_PAIR * 2


@pytest.mark.parametrize("case", ["one", "alternating", "disabled"])
async def test_guarded_missing_same_frame_pair_or_disabled_confirm_never_clicks(rig, case):
    def frame():
        if case == "disabled":
            return _guarded_frame("first", "second", "middle", "right", disabled=True)
        marker = "second" if case == "alternating" and rig.grabs % 2 else "first"
        return _guarded_frame(marker, "middle", "right")

    rig.frame = frame
    result = await run(rig, _guarded_rules(), confirm=1, max_actions=1, duration_ms=160)
    assert result["frames"] == 1 and result["inputs"] == 0
    assert result["reason"] == "initial_missing"
    assert not result["events"] and not rig.events and rig.xy == (0, 0)


async def test_guarded_error_overrides_visible_confirm(rig):
    rig.frame = lambda: _guarded_frame("first", "second", "middle", "right", "error")
    result = await run(rig, _guarded_rules(), confirm=1, max_actions=1)
    assert result["reason"] == "matched:error" and result["inputs"] == 0
    assert not rig.events and rig.xy == (0, 0)


async def test_guarded_takeover_after_first_release_blocks_second_click(rig, monkeypatch):
    send = uia.SendInput

    def take_over(item):
        result = send(item)
        if rig.events == _CLICK_PAIR:
            rig.owner._last_physical_event = perf_counter()
        return result

    monkeypatch.setattr(uia, "SendInput", take_over)
    rig.frame = lambda: (
        _guarded_frame("ready", "first", "second", "middle", "right")
        if rig.events else _guarded_frame("ready", "middle", "right")
    )
    with pytest.raises(ToolError, match="CONTROL_PREEMPTED") as blocked:
        await run(rig, _guarded_rules(True), confirm=1, cooldown_ms=0, max_actions=2)
    assert "executed_steps" in str(blocked.value) and "Do not repeat" in str(blocked.value)
    assert rig.owner._state == "user"
    assert rig.xy == (100, 135) and rig.events == _CLICK_PAIR
