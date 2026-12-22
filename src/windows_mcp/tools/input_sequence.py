"""前台窗口内的短键鼠序列，按时间执行，每帧声明完整的按住状态。"""

import asyncio
import base64
import ctypes
import struct
from contextlib import contextmanager
from functools import partial
from typing import Annotated, Literal

import win32con
import win32gui
import win32process
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from windows_mcp import uia
from windows_mcp.desktop.control import ControlBlocked, get_controller
from windows_mcp.desktop.control_context import get_step_count
from windows_mcp.desktop.service import Desktop
from windows_mcp.tools.control_notifications import ControlToolGate

_POINT = Annotated[list[StrictInt], Field(min_length=2, max_length=2)]
_REGION = Annotated[list[StrictInt], Field(min_length=4, max_length=4)]
_NO_REPLAY = "Input may already have been sent. Do not repeat the sequence. Check progress first."
_BUTTONS = {
    "left": (uia.MouseEventFlag.LeftDown, uia.MouseEventFlag.LeftUp),
    "right": (uia.MouseEventFlag.RightDown, uia.MouseEventFlag.RightUp),
    "middle": (uia.MouseEventFlag.MiddleDown, uia.MouseEventFlag.MiddleUp),
}
_KEYS = {
    name: int(uia.SpecialKeyNames[name])
    for name in (
        "CTRL",
        "SHIFT",
        "ALT",
        "SPACE",
        "ENTER",
        "TAB",
        "ESC",
        "BACK",
        "DELETE",
        "INSERT",
        "LEFT",
        "RIGHT",
        "UP",
        "DOWN",
        "HOME",
        "END",
        "PAGEUP",
        "PAGEDOWN",
        *(f"F{i}" for i in range(1, 13)),
    )
}
_KEYS.update({c: ord(c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"})
_KEYS.update(BACKSPACE=_KEYS["BACK"], ESCAPE=_KEYS["ESC"], CONTROL=_KEYS["CTRL"])
_MODIFIERS = {_KEYS[k] for k in ("CTRL", "SHIFT", "ALT")}
_NAVIGATION = {
    _KEYS[k]
    for k in (
        "LEFT",
        "RIGHT",
        "UP",
        "DOWN",
        "HOME",
        "END",
        "PAGEUP",
        "PAGEDOWN",
        "INSERT",
        "DELETE",
    )
}


class Frame(BaseModel):
    """未列出的键和鼠标按钮在这一帧开始时松开，连续列出则保持按下。"""

    model_config = ConfigDict(extra="forbid")
    ms: StrictInt = Field(default=50, ge=8, le=5000)
    keys: list[str] = Field(default_factory=list, max_length=8)
    buttons: list[Literal["left", "right", "middle"]] = Field(default_factory=list, max_length=3)
    to: _POINT | None = None
    delta: _POINT | None = None
    wheel: StrictInt = Field(default=0, ge=-20, le=20)


def _send(event):
    # 仓库里的 SendInput 包装器只报告最后一项的结果，逐项检查。
    if uia.SendInput(event) != 1:
        raise ToolError("Windows rejected an input event. Check the target and its permissions.")


def _key_events(vk):
    # 部分键盘布局只返回方向键的低字节，显式区分独立导航键和数字小键盘。
    scan = ctypes.windll.user32.MapVirtualKeyW(vk, 4)
    if not (scan & 0xFF) or scan >> 8 not in (0, 0xE0):
        raise ValueError(f"No supported keyboard scan code for virtual key {vk}.")
    flag = uia.KeyboardEventFlag.KeyScanCode
    if scan >> 8 or vk in _NAVIGATION:
        flag |= uia.KeyboardEventFlag.ExtendedKey
    return (
        uia.KeyboardInput(0, scan & 0xFF, flag),
        uia.KeyboardInput(0, scan & 0xFF, flag | uia.KeyboardEventFlag.KeyUp),
    )


def _prepare(frames):
    """全量检查在第一次输入前完成，避免执行一半才发现参数错误。"""
    if not 1 <= len(frames) <= 64 or sum(f.ms for f in frames) > 5000:
        raise ValueError("Use 1 to 64 frames totalling at most 5000 ms.")
    events = {}
    plan = []
    for index, frame in enumerate(frames, 1):
        if frame.to and frame.delta:
            raise ValueError(f"Frame {index}: choose either to or delta.")
        if frame.to:
            Desktop._validate_screen_point(*frame.to)
        if frame.delta and any(abs(n) > 32767 for n in frame.delta):
            raise ValueError(f"Frame {index}: relative move exceeds 32767 units.")
        keys = []
        for key in frame.keys:
            vk = _KEYS.get(key.strip().upper())
            if vk is None:
                raise ValueError(f"Frame {index}: unsupported key {key!r}.")
            if vk not in events:
                events[vk] = _key_events(vk)
            keys.append(vk)
        for button in frame.buttons:
            if button not in events:
                events[button] = tuple(uia.MouseInput(0, 0, 0, flag) for flag in _BUTTONS[button])
        wanted = sorted(keys, key=lambda vk: vk not in _MODIFIERS) + frame.buttons
        if len(set(wanted)) != len(wanted):
            raise ValueError(f"Frame {index}: duplicate key or button.")
        plan.append((frame, wanted))
    return plan, events


def _check_point(target, point):
    hit = win32gui.WindowFromPoint(point)
    if not hit or win32gui.GetAncestor(hit, win32con.GA_ROOT) != target:
        raise ToolError("Pointer outside the foreground window. Check its position.")


def _check(owner, target, *, pointer=False):
    owner.checkpoint_current()
    if not target or win32gui.GetForegroundWindow() != target:
        raise ToolError(
            "Foreground window changed or mismatched. Check progress before continuing."
        )
    if pointer:
        _check_point(target, uia.GetCursorPos())


class _CaptureTarget:
    """序列与回图绑定同一前台窗口。局部区域采用虚拟桌面物理像素，右、下边界不含。"""

    def __init__(self, hwnd, region):
        self.owner = get_controller()
        self.hwnd = win32gui.GetForegroundWindow() if hwnd is None else hwnd
        _check(self.owner, self.hwnd)
        self.identity = win32process.GetWindowThreadProcessId(self.hwnd)
        self.rect = win32gui.GetWindowRect(self.hwnd)
        self.region = region
        self.check()

    def check(self, *, probes=True):
        _check(self.owner, self.hwnd)
        if (
            win32process.GetWindowThreadProcessId(self.hwnd) != self.identity
            or win32gui.GetWindowRect(self.hwnd) != self.rect
        ):
            raise ToolError("Foreground window changed, moved or resized.")
        if self.region is None or not probes:
            return
        left, top, right, bottom = self.region
        if not (left < right and top < bottom):
            raise ToolError("region requires positive width and height.")
        x, y, width, height = uia.GetVirtualScreenRect()
        if not (x <= left and y <= top and right <= x + width and bottom <= y + height):
            raise ToolError("region must fit entirely inside the virtual desktop.")
        x0, y0, x1, y1 = self.rect
        if not (x0 <= left and y0 <= top and right <= x1 and bottom <= y1):
            raise ToolError("region must fit entirely inside the foreground window.")
        # 窗口矩形不能反映局部遮挡，取图前后还需核实边角和中心的命中窗口。
        for point in (
            (left, top), (right - 1, top), (left, bottom - 1),
            (right - 1, bottom - 1), ((left + right) // 2, (top + bottom) // 2),
        ):
            _check_point(self.hwnd, point)

    async def settle(self, ms):
        # 已松开所有输入。等待动画时仍保留控制权检查，不阻塞事件循环。
        loop = asyncio.get_running_loop()
        end = loop.time() + ms / 1000
        while (remaining := end - loop.time()) > 0:
            self.check(probes=False)
            await asyncio.sleep(min(remaining, 0.01))
        self.check()


def _region_metadata(image, region):
    # Screenshot 输出 PNG。只读头部即可获得真实缩放尺寸，避免再次解码整张图；
    # 非整数缩放时宽高分别取整，不能用同一个名义比例换算两个方向。
    header = base64.b64decode(image.data[:32], validate=True)
    if len(header) != 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise ValueError("Invalid screenshot header.")
    width, height = struct.unpack_from(">II", header, 16)
    left, top, right, bottom = region
    if not (0 < width <= right - left and 0 < height <= bottom - top):
        raise ValueError("Unexpected screenshot dimensions.")
    scale = [(right - left) / width, (bottom - top) / height]
    return {"region": region, "origin": [left, top], "coordinate_scale": scale}


async def _play_frame(owner, target, frame, start, end):
    # 使用绝对截止时间，因调度落后时跳过过期的中间位置，不补发一串积压的移动。
    loop = asyncio.get_running_loop()
    origin = uia.GetCursorPos() if frame.to else (0, 0)
    previous = origin
    goal = frame.to or frame.delta
    while True:
        _check(owner, target, pointer=bool(frame.buttons))
        now = loop.time()
        if goal:
            fraction = min(1.0, max(0.0, (now - start) / (end - start)))
            point = tuple(round(a + (b - a) * fraction) for a, b in zip(origin, goal))
            if point != previous:
                if frame.to:
                    if frame.buttons:
                        _check_point(target, point)
                    if not uia.SetCursorPos(*point):
                        raise ToolError("Windows rejected the cursor move.")
                else:
                    dx, dy = point[0] - previous[0], point[1] - previous[1]
                    _send(uia.MouseInput(dx, dy, 0, uia.MouseEventFlag.Move))
                owner.record_step_current()
                previous = point
        if now >= end:
            if frame.to and uia.GetCursorPos() != tuple(frame.to):
                raise ToolError("Cursor did not reach the requested position. Sequence stopped.")
            return
        await asyncio.sleep(min(0.01, end - now))


@contextmanager
def held_inputs(owner, target, events, *, before_press=None, before_mouse=None):
    """序列播放与视觉控制共用一份按住状态和释放逻辑。"""
    held = {}

    def transition(wanted):
        for key in reversed(tuple(held)):
            if key not in wanted:
                owner.input_ledger.release(held[key])
                del held[key]
                owner.record_step_current()
        for key in wanted:
            if key in held:
                continue
            is_mouse = isinstance(key, str)
            _check(owner, target, pointer=is_mouse)
            if before_press:
                before_press()
            if is_mouse and before_mouse:
                before_mouse()
            down, up = events[key]
            name = f"mouse:{key}" if is_mouse else f"key:{key}"
            physical = owner.physical_mouse_down if is_mouse else owner.physical_key_down
            held[key] = name
            owner.input_ledger.press(
                name, partial(_send, down), partial(_send, up), partial(physical, key)
            )
            owner.record_step_current()

    try:
        yield transition
    finally:
        # 接管和取消也必须松键。只清理本请求自己的输入，先松普通键再松修饰键。
        errors = []
        for name in reversed(held.values()):
            try:
                owner.input_ledger.release(name)
            except Exception as exc:
                errors.append(exc)
        if errors:
            if owner.enabled:
                owner._fail_open()
            raise ToolError("Input release failed. Stop and check held keys.") from errors[0]


async def play(frames, hwnd=None, *, capture_target=None):
    owner = get_controller()
    target = hwnd if hwnd is not None else win32gui.GetForegroundWindow()
    plan, events = _prepare(frames)
    loop = asyncio.get_running_loop()
    started = loop.time()
    # 移动鼠标和按下之间，窗口即使仍在前台，也可能已移动或更换进程。
    check_target = capture_target.check if capture_target is not None else None
    aim = None

    def check_aim():
        if aim is not None and uia.GetCursorPos() != aim:
            raise ToolError("Pointer left the requested position. Check progress.")

    with held_inputs(
        owner, target, events, before_press=check_target, before_mouse=check_aim
    ) as transition:
        for frame, wanted in plan:
            _check(owner, target)
            if frame.buttons and frame.to:
                _check_point(target, tuple(frame.to))
            transition(wanted)
            if frame.wheel:
                if check_target:
                    check_target()
                _check(owner, target, pointer=True)
                check_aim()
                _send(uia.MouseInput(0, 0, frame.wheel * 120, uia.MouseEventFlag.Wheel))
                owner.record_step_current()
            # 以实际按下的时刻计时，避免偶发调度延迟把后续几次按键挤在一起。
            start = loop.time()
            await _play_frame(owner, target, frame, start, start + frame.ms / 1000)
            if frame.to:
                aim = tuple(frame.to)
            elif frame.delta:
                # 相对移动会经过系统鼠标加速，不能再沿用原先的绝对坐标。
                aim = None
    return {
        "frames": len(plan),
        "elapsed_ms": round((loop.time() - started) * 1000),
        "hwnd": target,
    }


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="InputSequence",
        description=(
            "Run a short timed keyboard/mouse sequence locally in the foreground window. "
            "Combine input and one cropped verification image in the SAME call: screenshot=true, "
            "hwnd and region=[left,top,right,bottom] in desktop pixels (right/bottom exclusive), "
            "entirely inside that window and the virtual desktop. Omit region for full screen. "
            "With screenshot=true, settle_ms (0-300, default 0) waits after releasing all inputs. "
            "For a crop, screen position = origin + image pixel * coordinate_scale per axis. "
            "Use for games, overlapping holds, repeated taps and smooth dragging. "
            "Supply 1-64 frames of at least 8 ms, total <=5000 ms. Each frame lists ALL held keys and buttons "
            "for ms (default 50). Omitted inputs release, repeated ones stay down. "
            "Keys: letters, digits, arrows, Ctrl/Shift/Alt, Space, Enter, Esc, Tab, Backspace, "
            "Delete, Insert, Home/End, PageUp/PageDown, F1-F12. Buttons: left/right/middle. "
            "Movement happens DURING the hold. Use to=[x,y] for a screen point or delta=[dx,dy] "
            "for relative motion. Position the pointer in an earlier frame before pressing. "
            "wheel is signed notches, positive up. Example frames: "
            '[{"keys":["w"],"ms":160},{"keys":["w","space"],"delta":[60,0],"ms":70},'
            '{"keys":["w"],"ms":120}]. Pass hwnd to require an exact foreground window. '
            "Stops on focus change or takeover. Releases holds at the end. "
            "If verification fails, inspect the result without replaying the sequence."
        ),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False),
    )
    async def input_sequence(
        frames: Annotated[list[Frame], Field(min_length=1, max_length=64)],
        hwnd: Annotated[StrictInt, Field(gt=0)] | None = None,
        screenshot: bool = False,
        region: _REGION | None = None,
        settle_ms: Annotated[StrictInt, Field(ge=0, le=300)] = 0,
    ) -> ToolResult:
        if region is not None and (not screenshot or hwnd is None):
            raise ToolError("region requires screenshot=true and an explicit foreground hwnd.")
        if settle_ms and not screenshot:
            raise ToolError("settle_ms requires screenshot=true.")
        capture = await mcp.get_tool("Screenshot") if screenshot else None
        if screenshot and capture is None:
            raise ToolError("Screenshot is unavailable. No sequence was started.")
        try:
            target = _CaptureTarget(hwnd, region) if screenshot else None
            result = await play(frames, target.hwnd if target else hwnd, capture_target=target)
        except ControlBlocked as exc:
            # FastMCP 在外层中间件之前包装非工具异常，需在此保留错误码及已执行步数。
            raise ControlToolGate._blocked(exc) from exc
        except Exception as exc:
            if get_step_count():
                raise ToolError(f"{exc} {_NO_REPLAY}") from exc
            raise
        message = f"Sent {result['frames']} frames in {result['elapsed_ms']} ms. Holds released."
        images = []
        if target:
            try:
                await target.settle(settle_ms)
                shot = await capture._run({"region": region} if region is not None else {})
                target.check()
                images = [item for item in shot.content if isinstance(item, ImageContent)]
                if not images:
                    raise ToolError("Screenshot returned no image.")
                if region is not None:
                    if len(images) != 1:
                        raise ToolError("Expected one cropped screenshot.")
                    result.update(_region_metadata(images[0], region))
                    sx, sy = result["coordinate_scale"]
                    message += (
                        f"\nScreenshot Region: {region}. Origin: {result['origin']}. "
                        f"Coordinate scale (x,y): [{sx:.8g}, {sy:.8g}]. "
                        "Screen = origin + image pixel × scale, per axis."
                    )
                else:
                    for item in shot.content:
                        if isinstance(item, TextContent) and "Cursor Position:" in item.text:
                            message += "\n" + item.text.partition("Active Desktop:")[0].strip()
            except ControlBlocked as exc:
                raise ControlToolGate._blocked(exc) from exc
            except Exception as exc:
                reason = str(exc) if isinstance(exc, ToolError) else "Screenshot failed."
                raise ToolError(f"{message} {reason} {_NO_REPLAY}") from exc
        return ToolResult(
            content=[TextContent(type="text", text=message), *images], structured_content=result
        )
