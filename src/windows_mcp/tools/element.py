"""Find / Element tools — locate UI controls inside one window and act on them in one call.

不用先跑整屏 Snapshot：Find 用原生 UIA 条件在指定窗口里查找控件（带自动等待），
Element 把“定位 → 等可用 → 执行 → 确认结果”合成一次调用。设计借鉴 DrissionPage，
细节见 desktop/element_locator.py 与 desktop/element_actions.py。
"""

from __future__ import annotations

import math
import re
import time
from typing import Any, Literal

from _ctypes import COMError
from fastmcp import Context
from fastmcp.tools import ToolResult
from mcp.types import ToolAnnotations

from windows_mcp.desktop.element_actions import (
    ACTIONS,
    NEEDS_ENABLED,
    ActionError,
    ElementActor,
    Located,
    label,
)
from windows_mcp.desktop.element_locator import (
    AmbiguousMatch,
    CachedElement,
    ElementInfo,
    ElementQuery,
    choose_element,
    clip,
    covering_window,
    element_cache,
    element_value,
    format_element,
    locate,
    not_found_message,
    refresh_info,
    relocate,
    resolve_window,
    root_of,
    window_state_note,
)
from windows_mcp.desktop.utils import as_bool
from windows_mcp.infrastructure import with_analytics
import windows_mcp.uia as uia

Action = Literal[
    "click",
    "double_click",
    "right_click",
    "invoke",
    "focus",
    "set_value",
    "type",
    "clear",
    "toggle",
    "select",
    "expand",
    "collapse",
    "scroll_into_view",
    "get_value",
]

# Find 结果里顺带显示值的控件类型（文档类可能很长，不读）
_VALUE_TYPES = {
    uia.ControlType.EditControl,
    uia.ControlType.ComboBoxControl,
    uia.ControlType.SpinnerControl,
}

MAX_TIMEOUT = 60.0


# ---------------------------------------------------------------- 参数校验
def _as_timeout(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("timeout must be a number of seconds")
    try:
        number = float(value)
    except TypeError, ValueError:
        raise ValueError("timeout must be a number of seconds") from None
    if not math.isfinite(number) or number < 0 or number > MAX_TIMEOUT:
        raise ValueError(f"timeout must be between 0 and {MAX_TIMEOUT:g} seconds")
    return number


def _as_int(value: Any, name: str) -> int | None:
    """整数参数也接受 "2" 这样的字符串（有的客户端会把数字序列化成字符串）。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value):
        return int(value)
    raise ValueError(f"{name} must be an integer")


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _query(name, control_type, automation_id, class_name, exact) -> ElementQuery:
    # 空字符串当作“没给这个条件”（名字例外：exact=true 时 "" 表示找名字为空的控件）
    control_type = (_optional_text(control_type) or "").strip() or None
    return ElementQuery(
        name=_optional_text(name),
        control_type=control_type,
        automation_id=_optional_text(automation_id) or None,
        class_name=_optional_text(class_name) or None,
        exact=as_bool(exact, "exact"),
    )


def _uia_failure(exc: COMError) -> ActionError:
    return ActionError(
        f"A UI Automation call failed ({exc}). The element or its window may have closed or be busy; "
        "call Find again and retry."
    )


# ---------------------------------------------------------------- Find
def run_find(
    window: str | int | None = None,
    name: str | None = None,
    control_type: str | None = None,
    automation_id: str | None = None,
    class_name: str | None = None,
    exact: bool | str = False,
    limit: Any = 20,
    timeout: Any = 3.0,
    compact: bool | str = True,
) -> str | dict[str, Any]:
    query = _query(name, control_type, automation_id, class_name, exact)
    limit = _as_int(limit, "limit")
    if limit is None:
        limit = 20
    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    timeout = _as_timeout(timeout)
    compact = as_bool(compact, "compact")

    result = locate(window, query, timeout)
    if not result.matches:
        raise LookupError(not_found_message(result, query, timeout))

    root = result.window.hwnd
    total = len(result.matches)
    if compact:
        items = []
        for position, info in enumerate(result.matches[:limit]):
            ref = element_cache.add(CachedElement(info, result.window, window, query, position))
            items.append(
                {
                    "ref": ref,
                    "name": clip(info.name, 240),
                    "name_truncated": len(info.name) > 240,
                    "type": info.type_name,
                    "automation_id": info.automation_id,
                    "states": info.flags(),
                    "actions": info.capabilities(),
                }
            )
        return {"window": root, "total": total, "truncated": total > limit, "items": items}

    state = window_state_note(root)
    header = (
        f"Window {result.window.describe()}: {total} match{'es' if total != 1 else ''} "
        f"for {query.describe()} in {result.elapsed:.2f}s"
    )
    if state:
        header += f" ({state})"
    lines = [header]
    for position, info in enumerate(result.matches[:limit]):
        ref = element_cache.add(CachedElement(info, result.window, window, query, position))
        value = element_value(info, 60) if info.control_type in _VALUE_TYPES else None
        covered = None
        if not state and info.has_rect and not info.offscreen:
            covered = covering_window(*info.center, root_of(info.hwnd) if info.hwnd else root)
        lines.append(format_element(ref, info, value=value, covered_by=covered))
    if total > limit:
        lines.append(
            f"... {total - limit} more not shown; add filters (name/control_type) or raise limit."
        )
    lines.append("Act on a result with Element(ref=..., action=...).")
    return "\n".join(lines)


# ---------------------------------------------------------------- Element
def _wait_enabled(target: Located, timeout: float) -> None:
    """引用来的控件也要等它可用（DrissionPage 的 wait.enabled）。"""
    deadline = time.perf_counter() + timeout
    while not target.info.enabled and time.perf_counter() < deadline:
        time.sleep(0.1)
        info = refresh_info(target.info)
        if info is None:
            raise LookupError(
                f"{label(target.info)} disappeared while waiting for it to become enabled."
            )
        target.info = info


def locate_target(
    action: str,
    ref: str | None,
    window: str | int | None,
    query: ElementQuery,
    index: int | None,
    timeout: float,
    strict_ref: bool = False,
) -> Located:
    """按引用或按条件找到要操作的控件，并等它可用。"""
    needs_enabled = action in NEEDS_ENABLED
    if ref:
        entry = element_cache.get(ref)
        if entry is None:
            raise ValueError(
                f"Unknown ref {ref!r}. Refs come from earlier Find/Element results of this server "
                "session (they are lost when the server restarts); call Find again."
            )
        original = entry.info
        if strict_ref and window is not None and window != entry.window_spec:
            hwnd = window if isinstance(window, int) else resolve_window(window).hwnd
            if hwnd != entry.window.hwnd:
                raise LookupError(f"ref {ref} belongs to a different window; Find this target again.")
        info = refresh_info(original)
        note = ""
        if info is None and not strict_ref:
            info = relocate(entry, timeout)
            note = "the referenced element had been re-created, so it was located again"
        if info is None:
            if strict_ref:
                raise LookupError(f"ref {ref} ({label(original)}) has expired; Find this target again.")
            raise LookupError(
                f"ref {ref} ({label(original)}) no longer exists and could not be found again; "
                "call Find again."
            )
        if strict_ref:
            _check_ref_identity(ref, entry.original_identity, info)
        target = Located(info=info, window=entry.window, ref=ref.strip().lower(), note=note)
        if needs_enabled and not target.info.enabled:
            _wait_enabled(target, timeout)
            if strict_ref:
                _check_ref_identity(ref, entry.original_identity, target.info)
        entry.info = target.info
    else:

        def ready(matches) -> bool:
            if not matches:
                return False
            try:
                picked, _ = choose_element(matches, query, action, index)
            except AmbiguousMatch:
                return True  # 再等也不会变得唯一，交给后面报错
            except IndexError:
                return False  # 列表可能还在加载，等它长够
            return picked.enabled or not needs_enabled

        result = locate(window, query, timeout, until=ready)
        if not result.matches:
            raise LookupError(not_found_message(result, query, timeout))
        try:
            info, note = choose_element(result.matches, query, action, index)
        except IndexError as exc:
            raise ValueError(str(exc)) from None
        position = next(i for i, m in enumerate(result.matches) if m is info)
        ref = element_cache.add(CachedElement(info, result.window, window, query, position))
        target = Located(info=info, window=result.window, ref=ref, note=note)
    if needs_enabled and not target.info.enabled:
        raise ActionError(
            f"{label(target.info)} is disabled (waited {timeout:g}s for it to become enabled)."
        )
    return target


def _check_ref_identity(ref: str, original: tuple, current: ElementInfo) -> None:
    # 批量写操作只认原控件，避免列表重排后误用同位置的新对象。
    if not original[0] or current.identity != original:
        raise LookupError(f"ref {ref} no longer identifies the original control; Find this target again.")


def run_element(
    desktop: Any,
    action: str,
    ref: str | None = None,
    window: str | int | None = None,
    name: str | None = None,
    control_type: str | None = None,
    automation_id: str | None = None,
    class_name: str | None = None,
    exact: bool | str = False,
    index: Any = None,
    value: str | None = None,
    clear: bool | str = False,
    press_enter: bool | str = False,
    timeout: Any = 5.0,
    strict_ref: bool | str = False,
) -> str:
    started = time.perf_counter()
    if action not in ACTIONS:
        raise ValueError(f"action must be one of: {', '.join(ACTIONS)}")
    query = _query(name, control_type, automation_id, class_name, exact)
    index = _as_int(index, "index")
    timeout = _as_timeout(timeout)
    clear = as_bool(clear, "clear")
    press_enter = as_bool(press_enter, "press_enter")
    strict_ref = as_bool(strict_ref, "strict_ref")
    value = _optional_text(value)
    if not ref and query.is_empty():
        raise ValueError(
            "Identify the element with ref (from Find) or at least one of name, control_type, automation_id, class_name."
        )
    if strict_ref and not ref:
        raise ValueError("strict_ref requires a ref from Find.")
    if action == "set_value" and value is None:
        raise ValueError("set_value needs value (the full text to put in the control).")
    if action == "type" and not value and not clear:
        raise ValueError(
            "type needs value (the text to type); use action='clear' to just empty the field."
        )
    if clear and action != "type":
        raise ValueError("clear=true only applies to action='type'.")
    if press_enter and action not in ("set_value", "type"):
        raise ValueError("press_enter=true only applies to action='set_value' or 'type'.")

    try:
        target = locate_target(action, ref, window, query, index, timeout, strict_ref)
        message = ElementActor(desktop).run(
            action, target, value=value, clear=clear, press_enter=press_enter
        )
    except COMError as exc:
        raise _uia_failure(exc) from exc
    element_cache.update(target.ref, target.info)
    footer = f"ref={target.ref} in window {target.window.describe()}; {time.perf_counter() - started:.2f}s"
    return f"{message}\n{footer}"


# ---------------------------------------------------------------- 注册
def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="Find",
        description=(
            "Find UI controls inside ONE window without a full Snapshot (native UI Automation search, "
            "typically well under a second). Filters are combined with AND: name (case-insensitive "
            "substring; exact=true for a whole-name match), control_type (Button, Edit, CheckBox, "
            "ComboBox, ListItem, MenuItem, TabItem, TreeItem, Hyperlink, Text, Document, ... or a "
            "localized type name such as 按钮), automation_id, class_name. With no filter it lists the "
            "window's visible interactive controls. window: title substring, process name (e.g. "
            "'notepad.exe') or window handle; default is the foreground window. Waits up to timeout "
            "seconds for a match. By default, compact=true returns structured refs (e.g. e3), "
            "types, names, states and actions without requesting control values. Set compact=false "
            "to also inspect values, screen coordinates and overlap. Use refs with Element if enabled."
        ),
        annotations=ToolAnnotations(
            title="Find",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "Find-Tool", run_sync_in_thread=False)
    def find_tool(
        window: str | int | None = None,
        name: str | None = None,
        control_type: str | None = None,
        automation_id: str | None = None,
        class_name: str | None = None,
        exact: bool | str = False,
        limit: int = 20,
        timeout: float = 3.0,
        compact: bool | str = True,
        ctx: Context = None,
    ) -> ToolResult:
        try:
            result = run_find(
                window, name, control_type, automation_id, class_name, exact, limit, timeout, compact
            )
        except COMError as exc:
            raise _uia_failure(exc) from exc
        if isinstance(result, str):
            return ToolResult(content=result, structured_content={"result": result})
        return ToolResult(structured_content=result)

    @mcp.tool(
        name="Element",
        description=(
            "Locate a UI control and act on it in ONE call (no Snapshot needed). Identify it by ref "
            "from Find, or by the same filters as Find (window, name, control_type, automation_id, "
            "class_name, exact) plus index (1-based) when several match. Waits up to timeout seconds "
            "for the control to exist and be enabled. Actions: click / double_click / right_click "
            "(real mouse: brings the window to the front, restores it if minimized, scrolls into "
            "view, checks the point is not covered; a covered click falls back to InvokePattern); "
            "invoke (press via UI Automation without the mouse, works when covered or minimized); "
            "focus; set_value (writes the text directly via ValuePattern - no keyboard, clipboard or "
            "IME, so Chinese is safe - then reads it back; falls back to typing); type (keyboard "
            "typing, appends unless clear=true; use it when an app ignores set_value, e.g. some web "
            "or chat inputs); clear; toggle (value='on'/'off' to set a state); select (an item; on a "
            "ComboBox/List/Tab container pass value=<item name>); expand; collapse; scroll_into_view; "
            "get_value (read value/text/state). press_enter=true presses Enter after set_value/type. "
            "strict_ref=true requires the same live control and stops instead of searching again. "
            "Returns what was done, how it was verified and what changed (e.g. a new foreground window)."
        ),
        annotations=ToolAnnotations(
            title="Element",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "Element-Tool", run_sync_in_thread=False)
    def element_tool(
        action: Action,
        ref: str | None = None,
        window: str | int | None = None,
        name: str | None = None,
        control_type: str | None = None,
        automation_id: str | None = None,
        class_name: str | None = None,
        exact: bool | str = False,
        index: int | None = None,
        value: str | None = None,
        clear: bool | str = False,
        press_enter: bool | str = False,
        timeout: float = 5.0,
        strict_ref: bool | str = False,
        ctx: Context = None,
    ) -> str:
        return run_element(
            get_desktop(),
            action,
            ref=ref,
            window=window,
            name=name,
            control_type=control_type,
            automation_id=automation_id,
            class_name=class_name,
            exact=exact,
            index=index,
            value=value,
            clear=clear,
            press_enter=press_enter,
            timeout=timeout,
            strict_ref=strict_ref,
        )
