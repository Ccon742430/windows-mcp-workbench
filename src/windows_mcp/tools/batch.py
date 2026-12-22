"""Batch tool — 一次调用按顺序执行多个桌面动作，遇到第一处失败就停。

- 每一步就是调用一个现有工具（同样的参数、同样的校验），由 FastMCP 直接执行、不再经过门控中间件；
  门控只对 Batch 整体做一次：等用户停手、占用控制权、执行期间拦截物理输入。
- 每步开始前检查控制权：用户中途把鼠标移远接管（或在 Wait 期间接管）就不再开始下一步。
- 只允许桌面动作和只读定位（STEP_TOOLS）。PowerShell/FileSystem/Registry/Process/Scrape 不能放进来：
  客户端是按工具名逐次审批的，塞进 Batch 等于绕过审批。
- 执行期间各工具不各自汇报“做完后怎样了”（after_state.quiet），整批结束统一汇报一次。
"""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any, Literal

from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import ImageContent, TextContent, ToolAnnotations

from windows_mcp.desktop import after_state
from windows_mcp.infrastructure import run_uia_affine, with_analytics

STEP_TOOLS = (
    "Element",
    "Find",
    "Click",
    "Type",
    "Scroll",
    "Move",
    "Shortcut",
    "Wait",
    "WaitFor",
    "App",
    "MultiEdit",
    "MultiSelect",
)
MAX_STEPS = 30
# 执行期间物理输入被拦截，单步等待不宜过长
MAX_WAIT_SECONDS = 10
MAX_WAITFOR_SECONDS = 30
# 单步结果的长度上限（Find 列表等可能很长）
STEP_TEXT_LIMIT = 1500

_CANONICAL = {name.lower(): name for name in STEP_TOOLS}
_FASTMCP_PREFIX = re.compile(r"^Error calling tool '[^']*': ")


# ---------------------------------------------------------------- 参数解析
def _number(value: Any) -> float | None:
    """尽量把参数读成数字（客户端可能把数字序列化成字符串）；读不出来交给工具自己校验。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None


def _check_limits(number: int, name: str, args: dict[str, Any]) -> None:
    if name == "App" and str(args.get("mode", "launch")).strip() == "launch_executable":
        raise ValueError(
            f"step {number}: App mode 'launch_executable' cannot run inside Batch; call App on its own."
        )
    if name == "Wait":
        duration = _number(args.get("duration"))
        if duration is not None and duration > MAX_WAIT_SECONDS:
            raise ValueError(
                f"step {number}: Wait inside Batch is limited to {MAX_WAIT_SECONDS} s "
                "(physical input is blocked while a batch runs); use WaitFor for a condition."
            )
    if name == "WaitFor":
        timeout = _number(args.get("timeout", 10))
        if timeout is not None and timeout > MAX_WAITFOR_SECONDS:
            raise ValueError(
                f"step {number}: WaitFor timeout inside Batch is limited to {MAX_WAITFOR_SECONDS} s."
            )


def parse_steps(steps: Any) -> list[tuple[str, dict[str, Any]]]:
    """校验全部步骤（一步都不执行），返回 [(工具名, 参数), ...]。

    每步写成 {"tool": "Element", "action": "click", "name": "保存"}，
    或 {"tool": "Element", "args": {...}}；工具名不分大小写。
    """
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except json.JSONDecodeError as exc:
            raise ValueError(f"steps must be a JSON list of step objects ({exc}).") from None
    if not isinstance(steps, list) or not steps:
        raise ValueError('steps must be a non-empty list like [{"tool": "Shortcut", "shortcut": "ctrl+s"}].')
    if len(steps) > MAX_STEPS:
        raise ValueError(f"A batch can hold at most {MAX_STEPS} steps; split it.")
    parsed = []
    for number, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise ValueError(f'step {number} must be an object like {{"tool": "Element", ...}}.')
        raw = step.get("tool")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f'step {number} needs "tool" (one of: {", ".join(STEP_TOOLS)}).')
        name = _CANONICAL.get(raw.strip().lower())
        if name is None:
            raise ValueError(
                f"step {number}: {raw!r} cannot run inside Batch. Allowed: {', '.join(STEP_TOOLS)}."
            )
        if "args" in step:
            extra = sorted(set(step) - {"tool", "args"})
            if extra:
                raise ValueError(
                    f'step {number}: put every argument inside "args" or none of them (extra keys: {extra}).'
                )
            args = step["args"]
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    pass  # 下面按类型报错
            if not isinstance(args, dict):
                raise ValueError(f'step {number}: "args" must be an object.')
        else:
            args = {key: value for key, value in step.items() if key != "tool"}
        _check_limits(number, name, args)
        if "refs" in args:
            refs = args["refs"]
            if (
                name != "Element"
                or "ref" in args
                or not isinstance(refs, list)
                or not refs
                or any(not isinstance(ref, str) or not re.fullmatch(r"e[1-9]\d*", ref, re.I) for ref in refs)
            ):
                raise ValueError(
                    f"step {number}: refs requires Element with a non-empty list of Find refs and no ref."
                )
            if len({ref.lower() for ref in refs}) != len(refs):
                raise ValueError(f"step {number}: refs contains duplicate controls.")
            if len(parsed) + len(refs) > MAX_STEPS:
                raise ValueError(f"A batch can hold at most {MAX_STEPS} steps after expanding refs.")
            single = {key: value for key, value in args.items() if key != "refs"}
            parsed.extend((name, {**single, "ref": ref, "strict_ref": True}) for ref in refs)
        else:
            parsed.append((name, dict(args)))
    if len(parsed) > MAX_STEPS:
        raise ValueError(f"A batch can hold at most {MAX_STEPS} steps after expanding refs.")
    return parsed


# ---------------------------------------------------------------- 结果整理
def control_cause(exc: BaseException) -> BaseException | None:
    """顺着异常链找控制权相关的异常（FastMCP 会把工具里的异常包成 ToolError）。"""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.control_ledger import InputUnavailable

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, (ControlBlocked, InputUnavailable)):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _error_text(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    return _FASTMCP_PREFIX.sub("", text)


def _format_step(number: int, name: str, text: str) -> str:
    text = text.strip() or "done"
    if len(text) > STEP_TEXT_LIMIT:
        text = text[:STEP_TEXT_LIMIT] + f"… ({len(text) - STEP_TEXT_LIMIT} more chars)"
    first, *rest = text.splitlines()
    return "\n".join([f"{number}. {name}: {first}", *("   " + line for line in rest)])


def _split_content(result: ToolResult) -> tuple[str, list[ImageContent]]:
    texts, images = [], []
    for item in result.content or []:
        if isinstance(item, TextContent):
            texts.append(item.text)
        elif isinstance(item, ImageContent):
            images.append(item)
    return "\n".join(texts), images


def _failure_text(number: int, total: int, name: str, exc: BaseException, elapsed: float) -> str:
    cause = control_cause(exc)
    if cause is not None:
        code = getattr(cause, "code", "CONTROL_PREEMPTED")
        return (
            f"Batch stopped at step {number} of {total} ({name}) after {elapsed:.2f}s: the user took "
            f"back the mouse/keyboard ({code}). Steps before it were done; the rest did not run. "
            "Do not poll or replay the batch. Wait for explicit handback, then verify progress."
        )
    return (
        f"Batch stopped at step {number} of {total} ({name}) after {elapsed:.2f}s: {_error_text(exc)}"
    )


# ---------------------------------------------------------------- 执行
async def _call_step(mcp: Any, name: str, args: dict[str, Any]) -> ToolResult:
    """直接运行工具本体（已在 Batch 的门控之内）。

    不走 mcp.call_tool：那条路径会把每个失败都当成服务器异常打出整段堆栈（logger.exception），
    而步骤失败是正常结果，报给模型即可。工具被禁用（如 WINDOWS_MCP_EXCLUDE_TOOLS）时 get_tool 返回 None。
    """
    tool = await mcp.get_tool(name)
    if tool is None:
        raise ValueError(f"{name} is not available on this server.")
    return await tool._run(args)


def _observation_delay(steps: list[tuple[str, dict[str, Any]]]) -> float:
    """无需等新窗口的批次立即读回状态，可能弹窗的动作保留原观察期。"""
    for name, args in steps:
        if name in ("Find", "Wait", "WaitFor"):
            continue
        if name == "App" and args.get("mode") == "switch":
            continue
        if (name == "Type" and args.get("press_enter", False) is False
                and not any(c in str(args.get("text", "")) for c in ("\r", "\n", "\t"))):
            continue
        return 0.3
    return 0.0


async def run_batch(mcp: Any, steps: Any, observe: str = "state") -> ToolResult:
    if observe not in ("state", "screenshot", "none"):
        raise ValueError("observe must be 'state', 'screenshot' or 'none'.")
    parsed = parse_steps(steps)
    from windows_mcp.desktop.control import get_controller

    # 先验证整批需要的工具，再读窗口或执行首步，防止末步被禁时已操作一半。
    required = {name for name, _ in parsed}
    if observe == "screenshot":
        required.add("Screenshot")
    for name in sorted(required):
        if await mcp.get_tool(name) is None:
            raise ToolError(f"{name} is unavailable. No batch step was started.")

    before = after_state.capture() if observe != "none" else None
    started = time.perf_counter()
    done: list[str] = []
    images: list[ImageContent] = []
    find_results: list[dict[str, Any]] = []
    failure: str | None = None
    with after_state.quiet():
        for number, (name, args) in enumerate(parsed, 1):
            step_started = False
            try:
                # 上一步执行期间（比如 Wait）用户接管了，就不再开始这一步
                get_controller().checkpoint_current()
                step_started = True
                result = await _call_step(mcp, name, args)
            except Exception as exc:
                failure = _failure_text(number, len(parsed), name, exc, time.perf_counter() - started)
                failure += (
                    "\nThis step was started. Check only this step's effect before retrying."
                    if step_started
                    else "\nThis step did not start."
                )
                if number < len(parsed):
                    skipped = ", ".join(f"{n} {tool}" for n, (tool, _) in enumerate(parsed[number:], number + 1))
                    failure += f"\nNot run: {skipped}."
                break
            text, step_images = _split_content(result)
            if name == "Find" and result.structured_content and "items" in result.structured_content:
                find_results.append({"step": number, "result": result.structured_content})
            images.extend(step_images)
            done.append(_format_step(number, name, text))
    elapsed = time.perf_counter() - started

    now = ""
    if before is not None:
        try:
            # 正常结束时等一下让最后一步弹出的窗口出现；失败时直接报现状
            now = await run_uia_affine(after_state.describe, before, 0.0 if failure else _observation_delay(parsed))
        except Exception:
            now = ""

    if failure is not None:
        parts = [failure]
        if done:
            parts.append("Done:\n" + "\n".join(done))
        if now:
            parts.append(now)
        raise ToolError("\n".join(parts))

    lines = [f"Batch: all {len(parsed)} steps done in {elapsed:.2f}s.", *done]
    if now:
        lines.append(now)
    content: list[TextContent | ImageContent] = [TextContent(type="text", text="\n".join(lines))]
    if observe == "screenshot":
        try:
            shot = await _call_step(mcp, "Screenshot", {})
            _, shot_images = _split_content(shot)
            images.extend(shot_images)
        except Exception as exc:
            content[0].text += f"\n(Screenshot failed: {_error_text(exc)})"
    content.extend(images)
    data = {"completed_steps": len(done), "total_steps": len(parsed)}
    if find_results:
        data["find_results"] = find_results
    return ToolResult(content=content, structured_content=data)


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="Batch",
        description=(
            "Run desktop actions in order, stopping at the first failure. Every named tool "
            "must be enabled on this server. Screenshot observation also requires Screenshot. "
            'steps: a list of objects, each {"tool": <name>, ...that tool\'s own arguments} '
            '(or {"tool": <name>, "args": {...}}). Allowed tools: Element, Find, Click, Type, Scroll, '
            f"Move, Shortcut, Wait (<= {MAX_WAIT_SECONDS} s), WaitFor (timeout <= {MAX_WAITFOR_SECONDS} s), "
            "App (not launch_executable), MultiEdit, MultiSelect; at most "
            f"{MAX_STEPS} steps, counting each target in an Element refs list separately. "
            'After one Find, an Element step can use "refs": ["e1", "e2"] to apply the same '
            "action to selected controls with strict identity checks. "
            "Put a read-only Find or WaitFor at the end to verify the batch result. "
            "Prefer Element steps (they find controls by name and wait for them) "
            "and put a WaitFor after a step that opens a window or loads content. The user's physical "
            "mouse/keyboard is blocked while a batch runs, so keep batches short; if the user moves the "
            "mouse far to take back control, the batch stops and reports which steps ran. "
            "observe: 'state' (default) ends with the foreground window, focused control and "
            "opened/closed windows; 'screenshot' also attaches a screenshot; 'none' skips it. "
            'Example: [{"tool": "Element", "window": "notepad.exe", "control_type": "Document", '
            '"action": "type", "value": "hello"}, {"tool": "Shortcut", "shortcut": "ctrl+s"}, '
            '{"tool": "WaitFor", "condition": "active_window", "text": "Save as"}, '
            '{"tool": "Element", "control_type": "Edit", "name": "File name", "action": "set_value", '
            '"value": "a.txt"}, {"tool": "Element", "control_type": "Button", "name": "Save", '
            '"action": "click"}]'
        ),
        annotations=ToolAnnotations(
            title="Batch",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "Batch-Tool")
    async def batch_tool(
        steps: list[dict[str, Any]] | str,
        observe: Literal["state", "screenshot", "none"] = "state",
        ctx: Context = None,
    ) -> ToolResult:
        return await run_batch(mcp, steps, observe)
