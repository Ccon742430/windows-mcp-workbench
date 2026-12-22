"""使用真实 Win32 输入结构和控制台账，在系统边界截下事件，不动当前桌面。"""

import asyncio
import base64
import io
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent
from PIL import Image

from windows_mcp import uia
from windows_mcp.desktop import service
from windows_mcp.desktop.control import ControlCoordinator
from windows_mcp.tools import input_sequence as seq
from windows_mcp.tools.control_notifications import ControlNotifier, ControlToolGate


@pytest.fixture
def rig(monkeypatch):
    owner = ControlCoordinator()
    owner._state = "ready"
    data = SimpleNamespace(owner=owner, hwnd=24, hit=24, xy=(20, 40), events=[])
    data.rect = (-200, 40, 820, 490)
    data.identity = (444, 555)

    def send(item):
        if item.type == 1:
            k = item.union.ki
            data.events.append(("key", k.wScan, k.dwFlags))
        else:
            m = item.union.mi
            data.events.append(("mouse", m.dx, m.dy, m.mouseData, m.dwFlags))
        return 1

    def move(x, y):
        data.xy = (x, y)
        return True

    monkeypatch.setattr(seq, "get_controller", lambda: owner)
    monkeypatch.setattr(seq.win32gui, "GetForegroundWindow", lambda: data.hwnd)
    monkeypatch.setattr(seq.win32gui, "GetWindowRect", lambda hwnd: data.rect)
    monkeypatch.setattr(seq.win32process, "GetWindowThreadProcessId", lambda hwnd: data.identity)
    monkeypatch.setattr(seq.win32gui, "WindowFromPoint", lambda pos: data.hit)
    monkeypatch.setattr(seq.win32gui, "GetAncestor", lambda h, mode: h)
    monkeypatch.setattr(uia, "GetCursorPos", lambda: data.xy)
    monkeypatch.setattr(uia, "GetVirtualScreenRect", lambda: (-800, 0, 1600, 900))
    monkeypatch.setattr(uia, "SetCursorPos", move)
    monkeypatch.setattr(uia, "SendInput", send)
    data.app = FastMCP("sequence")
    data.app.add_middleware(ControlToolGate(owner, ControlNotifier(owner)))
    seq.register(data.app, get_desktop=None, get_analytics=None)
    return data


def fake_image(width=10, height=10):
    buf = io.BytesIO()
    Image.new("RGB", (width, height)).save(buf, format="PNG")
    return ImageContent(type="image", mimeType="image/png", data=base64.b64encode(buf.getvalue()).decode())


async def request_image(rig, **options):
    body = {
        "frames": [{"keys": ["w"], "ms": 10}],
        "screenshot": True,
        "hwnd": 24,
        "region": [-200, 40, -179, 60],
        **options,
    }
    async with Client(rig.app) as client:
        return await client.call_tool("InputSequence", body, raise_on_error=False)


async def test_verified_crop_after_release(rig, monkeypatch):
    releases, captures = [], []
    release = rig.owner.input_ledger.release

    def released(key):
        release(key)
        releases.append(perf_counter())

    monkeypatch.setattr(rig.owner.input_ledger, "release", released)

    @rig.app.tool(name="Screenshot")
    def screenshot(region: list[int]):
        assert not rig.owner.input_ledger.pending()
        captures.append((region, perf_counter()))
        return ToolResult(content=[
            TextContent(type="text", text="Cursor Position: (0,0)\nActive Desktop: unrelated"),
            fake_image(),
        ])

    reply = await request_image(rig, settle_ms=35)
    assert not reply.is_error and len(releases) == len(captures) == 1
    assert captures[0][1] - releases[0] >= .033
    assert reply.data["region"] == captures[0][0] == [-200, 40, -179, 60]
    assert reply.data["origin"] == [-200, 40]
    assert reply.data["coordinate_scale"] == [2.1, 2]
    text = reply.content[0].text
    assert "Origin: [-200, 40]" in text and "2.1" in text and "unrelated" not in text
    assert isinstance(reply.content[1], ImageContent)
    assert [event[-1] for event in rig.events] == [8, 10]


@pytest.mark.parametrize(
    "bad",
    [
        {"hwnd": None}, {"hwnd": 25}, {"screenshot": False},
        {"region": []}, {"region": [1, 2, 3]}, {"region": [1, 2, 3, 4, 5]},
        {"region": [True, 50, 40, 80]}, {"region": [1, 50.0, 40, 80]},
        {"region": [1, 50, "40", 80]}, {"region": [1, 50, 1, 70]},
        {"region": [1, 55, 10, 53]}, {"region": [-201, 40, 10, 70]},
        {"region": [10, 39, 30, 70]}, {"region": [10, 40, 30, 491]},
        {"region": [790, 40, 801, 60]}, {"settle_ms": -1}, {"settle_ms": 301},
        {"settle_ms": True}, {"settle_ms": 2.0},
        {"screenshot": False, "region": None, "settle_ms": 10},
    ],
)
async def test_invalid_crop_or_settle_prevents_input(rig, bad):
    calls = []

    @rig.app.tool(name="Screenshot")
    def screenshot(region: list[int] | None = None):
        calls.append(region)

    reply = await request_image(rig, **bad)
    assert reply.is_error and not rig.events and not calls


async def test_crop_probe_checks_visible_window_and_exclusive_right_bottom(rig, monkeypatch):
    seen = []

    def hit(point):
        seen.append(point)
        return 30 if point == (795, 485) else 24

    monkeypatch.setattr(seq.win32gui, "WindowFromPoint", hit)

    @rig.app.tool(name="Screenshot")
    def screenshot(region: list[int]):
        return ToolResult(content=[fake_image()])

    result = await request_image(rig, region=[790, 480, 800, 490])
    assert result.is_error and not rig.events
    assert (799, 489) in seen and (795, 485) in seen and (800, 490) not in seen


@pytest.mark.parametrize("next_frame", [{"buttons": ["left"]}, {"wheel": 1}])
async def test_same_window_cursor_warp_blocks_next_input(rig, monkeypatch, next_frame):
    original = seq._play_frame

    async def warped(owner, target, frame, start, end):
        await original(owner, target, frame, start, end)
        rig.xy = (220, 100)

    monkeypatch.setattr(seq, "_play_frame", warped)
    with pytest.raises(ToolError, match="Pointer left"):
        await seq.play([seq.Frame(to=[90, 80], ms=12), seq.Frame(**next_frame, ms=12)])
    assert not rig.events and not rig.owner.input_ledger.pending()


async def test_move_between_aim_and_press_blocks_click(rig, monkeypatch):
    move = uia.SetCursorPos

    def moved(x, y):
        rig.rect = (-201, 40, 819, 490)
        return move(x, y)

    monkeypatch.setattr(uia, "SetCursorPos", moved)

    @rig.app.tool(name="Screenshot")
    async def screenshot(region: list[int]):
        raise AssertionError("must not capture a moved window")

    result = await request_image(
        rig, frames=[{"to": [90, 80], "ms": 12}, {"buttons": ["left"], "ms": 12}]
    )
    assert result.is_error and "Do not repeat" in result.content[0].text
    assert not rig.events and not rig.owner.input_ledger.pending()


@pytest.mark.parametrize("moment", ["settle", "capture"])
@pytest.mark.parametrize("cause", ["takeover", "focus", "move", "reuse"])
async def test_capture_invalidated_after_input_does_not_replay(rig, moment, cause):
    captures = []

    def change():
        if cause == "takeover":
            rig.owner._handle(("hotkey",))
        elif cause == "focus":
            rig.hwnd = 25
        elif cause == "move":
            rig.rect = (-201, 40, 819, 490)
        else:
            rig.identity = (444, 556)

    @rig.app.tool(name="Screenshot")
    async def screenshot(region: list[int]):
        captures.append(region)
        change()
        return ToolResult(content=[fake_image()])

    task = asyncio.create_task(request_image(rig, settle_ms=300 if moment == "settle" else 0))
    if moment == "settle":
        async with asyncio.timeout(2):
            while len(rig.events) < 2:
                await asyncio.sleep(.002)
        change()
    result = await task
    assert len(captures) == int(moment == "capture")
    assert result.is_error and not any(isinstance(i, ImageContent) for i in result.content)
    assert "Do not repeat" in result.content[0].text
    if cause == "takeover":
        assert "CONTROL_PREEMPTED" in result.content[0].text
        assert "executed_steps" in result.content[0].text
    assert [event[-1] for event in rig.events] == [8, 10]
    assert not rig.owner.input_ledger.pending() and rig.owner._active_calls == 0


@pytest.mark.parametrize("failure", ["exception", "empty", "oversized"])
async def test_failure_after_input_never_returns_unverified_image(rig, failure):
    @rig.app.tool(name="Screenshot")
    def screenshot(region: list[int]):
        if failure == "exception":
            raise RuntimeError("driver failed")
        if failure == "empty":
            return ToolResult(content=[TextContent(type="text", text="Please retry.")])
        return ToolResult(content=[fake_image(100, 100)])

    reply = await request_image(rig)
    assert reply.is_error and len(rig.events) == 2
    assert "Do not repeat" in reply.content[0].text
    assert not any(isinstance(i, ImageContent) for i in reply.content)


async def test_mcp_overlapping_hold_jump_look_and_final_capture(rig):
    @rig.app.tool(name="Screenshot")
    def screenshot():
        assert not rig.owner.input_ledger.pending()
        return ToolResult(
            content=[
                TextContent(
                    type="text",
                    text="Cursor Position: (4,5)\nScreenshot Coordinate Scale: 2\nActive Desktop: ignored",
                ),
                ImageContent(type="image", mimeType="image/png", data="eA=="),
            ]
        )

    frames = [
        {"keys": ["W"], "ms": 40},
        {"keys": ["W", "Space"], "delta": [37, -21], "ms": 70},
        {"keys": ["W"], "ms": 30},
    ]
    async with Client(rig.app) as client:
        reply = await client.call_tool(
            "InputSequence", {"frames": frames, "hwnd": 24, "screenshot": True}
        )
    assert any(isinstance(i, ImageContent) for i in reply.content)
    assert "Screenshot Coordinate Scale: 2" in reply.content[0].text
    assert "ignored" not in reply.content[0].text
    assert reply.data["frames"] == 3
    assert 130 <= reply.data["elapsed_ms"] < 700
    keys = [e for e in rig.events if e[0] == "key"]
    assert keys == [("key", 17, 8), ("key", 57, 8), ("key", 57, 10), ("key", 17, 10)]
    moves = [e for e in rig.events if e[0] == "mouse"]
    assert sum(m[1] for m in moves) == 37 and sum(m[2] for m in moves) == -21
    assert not rig.owner.input_ledger.pending() and rig.owner._active_calls == 0


async def test_drag_and_wheel(rig):
    await seq.play(
        [seq.Frame(to=[-120, 110]), seq.Frame(buttons=["left"], to=[300, 200]), seq.Frame(wheel=-2)]
    )
    assert rig.xy == (300, 200)
    assert [e[-1] for e in rig.events] == [2, 4, 0x0800]
    assert rig.events[-1][3] == (-240 & 0xFFFFFFFF)
    assert not rig.owner.input_ledger.pending()


@pytest.mark.parametrize(
    "bad",
    [
        {"ms": 0},
        {"ms": True},
        {"ms": 5000},
        {"keys": ["xyz"]},
        {"keys": ["ctrl", "control"]},
        {"to": [0, 1], "delta": [2, 3]},
        {"delta": [0, 33000]},
        {"to": [800, 1]},
        {"buttons": ["right", "right"]},
        {"typo": 1},
        {"wheel": -21},
    ],
)
async def test_rejects_bad_later_frame_before_first_input(rig, bad):
    async with Client(rig.app) as client:
        result = await client.call_tool(
            "InputSequence", {"frames": [{"keys": ["a"]}, bad]}, raise_on_error=False
        )
    assert result.is_error and not rig.events


async def test_gate_and_unavailable_screenshot_reject_before_input(rig):
    async with Client(rig.app) as client:
        body = {"frames": [{"keys": ["w"]}]}
        missing = await client.call_tool(
            "InputSequence", {**body, "screenshot": True}, raise_on_error=False
        )
        assert missing.is_error
        rig.owner._handle(("hotkey",))
        busy = await client.call_tool("InputSequence", body, raise_on_error=False)
        assert busy.is_error and "USER_CONTROL" in str(busy.content)
    assert not rig.events


async def test_foreground_and_pointer_guards(rig):
    with pytest.raises(ToolError, match="Foreground"):
        await seq.play([seq.Frame(keys=["W"])], hwnd=25)
    rig.hit = 25
    with pytest.raises(ToolError, match="Pointer"):
        await seq.play([seq.Frame(buttons=["left"])])
    assert not rig.events


@pytest.mark.parametrize("cause", ["cancel", "focus", "takeover"])
async def test_stop_releases_held_inputs_and_skips_next_frame(rig, cause):
    frames = [seq.Frame(ms=1000, keys=["right", "shift"], buttons=["right"]), seq.Frame(keys=["e"])]
    async with Client(rig.app) as client:
        task = asyncio.create_task(
            client.call_tool(
                "InputSequence", {"frames": [f.model_dump() for f in frames]}, raise_on_error=False
            )
        )
        async with asyncio.timeout(1):
            while len(rig.events) < 3:
                await asyncio.sleep(0.005)
        if cause == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if cause == "focus":
                rig.hwnd = 55
            else:
                rig.owner._handle(("hotkey",))
            assert (await asyncio.wait_for(task, 0.6)).is_error
        async with asyncio.timeout(0.8):
            while rig.owner._active_calls:
                await asyncio.sleep(0.01)
    assert [e[-1] for e in rig.events[:3]] == [8, 9, 8]
    assert sorted(e[-1] for e in rig.events[3:]) == [10, 11, 16]
    assert not rig.owner.input_ledger.pending()


async def test_rejected_second_down_does_not_leave_first_held(rig, monkeypatch):
    send = uia.SendInput

    def fail_one(event):
        return 0 if len(rig.events) == 1 and event.union.ki.dwFlags == 8 else send(event)

    monkeypatch.setattr(uia, "SendInput", fail_one)
    with pytest.raises(ToolError, match="rejected"):
        await seq.play([seq.Frame(keys=["shift", "w"])])
    assert rig.events[-1] == ("key", 42, 10)
    assert not rig.owner.input_ledger.pending()


def test_fast_scroll_click_shortcut_preserve_events(monkeypatch, rig):
    desk = service.Desktop.__new__(service.Desktop)
    wheel, click, keys = Mock(), Mock(), Mock()
    monkeypatch.setattr(service, "get_controller", lambda: rig.owner)
    monkeypatch.setattr(uia, "WheelDown", wheel)
    monkeypatch.setattr(uia, "Click", click)
    monkeypatch.setattr(uia, "SendKeys", keys)
    desk.scroll(wheel_times=4)
    desk.click((10, 10))
    desk.shortcut("Ctrl+a")
    assert [c.kwargs["waitTime"] for c in wheel.call_args_list] == [0, 0, 0, 0.05]
    assert click.call_args.kwargs["waitTime"] <= 0.1
    assert keys.call_args.kwargs["interval"] == 0.01
    assert keys.call_args.kwargs["waitTime"] <= 0.1


async def test_cursor_restricted_stops_before_click(rig, monkeypatch):
    monkeypatch.setattr(uia, "SetCursorPos", lambda *xy: True)
    with pytest.raises(ToolError, match="did not reach"):
        await seq.play([seq.Frame(to=[70, 120]), seq.Frame(buttons=["left"])])
    assert not rig.events


async def test_drag_destination_outside_foreground(rig, monkeypatch):
    monkeypatch.setattr(seq.win32gui, "WindowFromPoint", lambda pos: 25 if pos[0] > 50 else 24)
    with pytest.raises(ToolError, match="outside"):
        await seq.play([seq.Frame(to=[70, 120], buttons=["left"])])
    assert not rig.events


async def test_late_frame_does_not_collapse_next_hold(rig, monkeypatch):
    real = seq._play_frame
    durations = []

    async def late(owner, target, frame, start, end):
        durations.append(end - asyncio.get_running_loop().time())
        if len(durations) == 1:
            await asyncio.sleep(0.07)
        await real(owner, target, frame, start, end)

    monkeypatch.setattr(seq, "_play_frame", late)
    await seq.play([seq.Frame(ms=15, keys=[k]) for k in ("A", "B", "C")])
    assert all(d > 0.01 for d in durations)


async def test_release_failure_wakes_recovery_and_releases_remaining_keys(rig, monkeypatch):
    send = uia.SendInput

    def fail_release(event):
        key = event.union.ki
        if key.wScan == 17 and key.dwFlags == 10:
            return 0
        return send(event)

    monkeypatch.setattr(uia, "SendInput", fail_release)
    with pytest.raises(ToolError, match="release failed"):
        await seq.play([seq.Frame(keys=["shift", "w"])])
    assert rig.owner._emergency and rig.owner._release_requested.is_set()
    assert rig.owner.input_ledger.pending() == ("key:87",)
    assert rig.events[-1] == ("key", 42, 10)
    monkeypatch.setattr(uia, "SendInput", send)
    rig.owner._mark_unavailable()
    assert not rig.owner.input_ledger.pending()
