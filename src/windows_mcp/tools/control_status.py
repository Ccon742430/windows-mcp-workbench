"""只读控制权查询和单次有界等待。"""

import asyncio
from typing import Annotated

from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from windows_mcp.desktop.control import ControlCoordinator, get_controller

USER_CONTROL_HINT = (
    "Do not poll. If the user took over or paused, wait for explicit handback. "
    "For incidental input, use ControlStatus(timeout=12) once if needed. "
    "If still busy, stop desktop actions and notify the user once. "
    "Find and ListWindows can still read the desktop under the default policy."
)


async def _wait_for_idle(owner: ControlCoordinator, timeout: float) -> dict:
    """等控制器通知，不申请控制权。新输入只刷新空闲期，不延长本次等待。"""
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()

    def wake(status: dict) -> None:
        if status["state"] != "user":
            loop.call_soon_threadsafe(changed.set)

    # 先订阅再读状态，避免在两步之间漏掉交还。通知可能延迟，唤醒后以实时状态为准。
    unsubscribe = owner.subscribe(wake)
    try:
        async with asyncio.timeout(timeout):
            while True:
                changed.clear()
                status = await asyncio.to_thread(owner.status)
                if status["state"] != "user":
                    return {**status, "timed_out": False}
                await changed.wait()
    except TimeoutError:
        status = owner.snapshot_nowait()
        if status is None:
            raise ToolError(
                "Control status unavailable at timeout. Stop desktop actions. Do not poll."
            ) from None
        if status["state"] != "user":
            return {**status, "timed_out": False}
        return {
            **status,
            "timed_out": True,
            "hint": "Still under user control. Do not poll or retry. Stop desktop actions "
            "and notify the user once. Wait for explicit handback after a takeover.",
        }
    finally:
        unsubscribe()


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="ControlStatus",
        description=(
            "Read desktop control state immediately (timeout=0). For incidental user input, "
            "call once with timeout=12 to wait up to 12 seconds for state to leave 'user'. "
            "Do not poll or use as a preflight for each action. The wait never takes control. "
            "New input resets wait_seconds, never the timeout. A zero wait_seconds alone does "
            "not mean ready. On timed_out, stop desktop actions and notify the user once."
        ),
        annotations=ToolAnnotations(
            title="ControlStatus",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    async def control_status_tool(
        timeout: Annotated[float, Field(ge=0, le=30, allow_inf_nan=False)] = 0,
    ) -> dict:
        owner = get_controller()
        if timeout:
            return await _wait_for_idle(owner, timeout)
        status = await asyncio.to_thread(owner.status)
        if status["state"] == "user":
            return {**status, "hint": USER_CONTROL_HINT}
        return status
