"""Snapshot and Screenshot tools — desktop state capture."""

import logging

from mcp.types import ToolAnnotations
from windows_mcp.infrastructure import run_uia_affine, with_analytics
from fastmcp import Context
from fastmcp.exceptions import ToolError

from windows_mcp.tools._snapshot_helpers import (
    _as_bool,
    _as_region,
    capture_desktop_state,
    build_snapshot_response,
)

logger = logging.getLogger(__name__)

# Populated by register(); exposed for backward-compatible test imports.
state_tool = None
screenshot_tool = None


def register(mcp, *, get_desktop, get_analytics):
    global state_tool, screenshot_tool
    @mcp.tool(
        name='Snapshot',
        description=(
            "Inspect the whole desktop: focused/opened windows, a UI tree of interactive elements "
            "with click coordinates (x,y) and scrollable areas, and the visible text of documents and "
            "inputs. It is the heaviest observation (about 1-2 s and thousands of tokens), so use it "
            "when you do not know what is on screen. If you can name the control you want, skip it: "
            "Element acts on a control directly, Find lists one window's controls, and Batch runs "
            "several known steps in one call. Action tools already report the foreground window, "
            "focus and opened/closed windows afterwards, so do not Snapshot just to verify. "
            "Rows show [action: ...] only when it is not a plain click. Options: use_vision=True adds a "
            "screenshot if Screenshot is enabled (use_annotation=False hides boxes); use_ui_tree=False is a "
            "fast screenshot-only capture; words=True adds per-word click coordinates for text "
            "(off by default to save tokens; the text itself is always included); use_dom=True returns "
            "browser page elements instead of browser UI; display=[0] or [0,1] (zero-based display "
            "indices) or region=[left, top, right, bottom] in virtual-desktop pixels limits the area "
            "(region wins over display; an invalid region raises an error); "
            "width_reference_line/height_reference_line overlay a grid (needs use_vision)."
        ),
        annotations=ToolAnnotations(
            title="Snapshot",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "State-Tool", run_sync_in_thread=False)
    async def _state_tool(
        use_vision: bool | str = False,
        use_dom: bool | str = False,
        use_annotation: bool | str = True,
        use_ui_tree: bool | str = True,
        width_reference_line: int | None = None,
        height_reference_line: int | None = None,
        display: list[int] | None = None,
        region: list[int] | str | None = None,
        words: bool | str = False,
        ctx: Context = None,
    ):
        vision = _as_bool(use_vision)
        if vision and await mcp.get_tool("Screenshot") is None:
            raise ToolError("Screenshot is unavailable. No capture was started.")
        try:
            # 先在事件循环核对工具，再到专用线程访问 UIA。
            capture_result = await run_uia_affine(
                capture_desktop_state,
                get_desktop(),
                use_vision=vision,
                use_dom=_as_bool(use_dom),
                use_annotation=_as_bool(use_annotation),
                use_ui_tree=_as_bool(use_ui_tree),
                width_reference_line=width_reference_line,
                height_reference_line=height_reference_line,
                display=display,
                region=_as_region(region),
                tool_name="Snapshot tool",
                words=_as_bool(words),
            )
        except Exception as e:
            logger.warning(
                "Snapshot failed with display=%s region=%s use_vision=%s use_dom=%s",
                display,
                region,
                use_vision if 'use_vision' in locals() else None,
                use_dom if 'use_dom' in locals() else None,
                exc_info=True,
            )
            return [f'Error capturing desktop state: {str(e)}. Please try again.']

        return build_snapshot_response(capture_result, include_ui_details=True)

    @mcp.tool(
        name='Screenshot',
        description="Captures a fast screenshot-first desktop snapshot with cursor position, desktop/window summaries, and an image. This path skips UI tree extraction for speed. Use Snapshot when you need interactive element ids, scrollable regions, or browser DOM extraction. Set display=[0] or display=[0,1] using zero-based active Windows display indices to capture only those monitors. Set region=[left, top, right, bottom] in virtual-desktop pixel coordinates to capture only that rectangle instead of the whole screen/display — useful when you already know which area matters and want to save tokens; region takes precedence over display when both are given, and an invalid or out-of-bounds region raises an error rather than silently capturing something else. Note: the returned image may be downscaled for efficiency; when it is, multiply image coordinates by the ratio of original size to displayed size to get the actual screen coordinates for mouse actions (Click, Move, etc.).",
        annotations=ToolAnnotations(
            title="Screenshot",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "Screenshot-Tool")
    def _screenshot_tool(
        use_annotation: bool | str = False,
        width_reference_line: int | None = None,
        height_reference_line: int | None = None,
        display: list[int] | None = None,
        region: list[int] | str | None = None,
        ctx: Context = None,
    ):
        try:
            capture_result = capture_desktop_state(
                get_desktop(),
                use_vision=True,
                use_dom=False,
                use_annotation=_as_bool(use_annotation),
                use_ui_tree=False,
                width_reference_line=width_reference_line,
                height_reference_line=height_reference_line,
                display=display,
                region=_as_region(region),
                tool_name="Screenshot tool",
            )
        except Exception as e:
            logger.warning(
                "Screenshot failed with display=%s region=%s",
                display,
                region,
                exc_info=True,
            )
            return [f'Error capturing screenshot: {str(e)}. Please try again.']

        return build_snapshot_response(
            capture_result,
            include_ui_details=False,
            ui_detail_note="UI Tree: Skipped for fast screenshot-only capture. Call Snapshot when you need interactive or scrollable elements.",
        )

    state_tool = _state_tool
    screenshot_tool = _screenshot_tool
