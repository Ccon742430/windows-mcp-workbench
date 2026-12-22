"""App tool — launch, resize, switch applications."""

import json
import subprocess
from pathlib import Path
from typing import Literal

from mcp.types import ToolAnnotations
from windows_mcp.desktop import app_windows
from windows_mcp.desktop.after_state import maybe_capture, with_after
from windows_mcp.desktop.utils import as_bool
from windows_mcp.infrastructure import with_analytics
from fastmcp import Context


def _as_args(value: list[str] | str | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        args = value
    else:
        args = json.loads(value)
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("args must be a list of strings")
    return args


def _resolve_executable(executable: str) -> Path:
    path = Path(executable).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"Executable does not exist: {path}")
    return path


def _resolve_cwd(cwd: str | None) -> Path | None:
    if cwd is None:
        return None
    path = Path(cwd).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"Working directory does not exist: {path}")
    return path


def _launch_executable(
    executable: str,
    args: list[str] | str | None,
    cwd: str | None,
) -> str:
    resolved_executable = _resolve_executable(executable)
    resolved_cwd = _resolve_cwd(cwd)
    resolved_args = _as_args(args)

    process = subprocess.Popen(
        [str(resolved_executable), *resolved_args],
        cwd=str(resolved_cwd) if resolved_cwd is not None else None,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    return json.dumps(
        {
            "pid": process.pid,
            "executable": str(resolved_executable),
            "args": resolved_args,
            "cwd": str(resolved_cwd) if resolved_cwd is not None else None,
        },
        indent=2,
    )


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="App",
        description=(
            "Open/start/launch applications and manage windows. Keywords: open, start, launch, program, "
            "application, window, foreground, focus, resize, browser tab. The user's programs are usually "
            "already open (often minimized on the taskbar, browsers already logged in), so prefer switching "
            "to them. Modes: 'switch' brings an open window to the front, restoring it if minimized; name "
            "may be part of the window title, a program name (msedge, chrome.exe, notepad) or part of a "
            "browser tab title, in which case that tab is also selected. 'launch' opens a program by its "
            "Start Menu name, but if that program already has a window open it switches to it instead "
            "(new_window=true forces another instance). 'launch_executable' strictly starts one executable "
            "path with separated argv and optional cwd. 'resize' moves/resizes a named or the active window. "
            "Call ListWindows to see every open window and browser tab first. "
            "Prefer background execution when supported. If launching an application is known to "
            "take focus or disrupt the user, obtain permission first, reusing existing authorization. "
            "Launch can switch windows, so like other desktop actions it waits while the user is using the "
            "mouse/keyboard; this guidance is not server-enforced approval."
        ),
        annotations=ToolAnnotations(
            title="App",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "App-Tool", run_sync_in_thread=False)
    def app_tool(
        mode: Literal["launch", "launch_executable", "resize", "switch"] = "launch",
        name: str | None = None,
        window_loc: list[int] | None = None,
        window_size: list[int] | None = None,
        executable: str | None = None,
        args: list[str] | str | None = None,
        cwd: str | None = None,
        new_window: bool | str = False,
        ctx: Context = None,
    ):
        new_window = as_bool(new_window, "new_window")
        if new_window and mode != "launch":
            raise ValueError('new_window=true only applies to mode="launch"')
        exact_launch_inputs = (executable, args, cwd)
        if mode != "launch_executable" and any(value is not None for value in exact_launch_inputs):
            raise ValueError('executable, args, and cwd require mode="launch_executable"')

        if mode == "launch_executable":
            if executable is None:
                raise ValueError('executable is required for mode="launch_executable"')
            if name is not None or window_loc is not None or window_size is not None:
                raise ValueError(
                    "name, window_loc, and window_size are not supported for "
                    'mode="launch_executable"'
                )
            return _launch_executable(executable, args, cwd)

        # 启动、切换会换前台窗口：返回值顺带汇报现状（调整大小不必）
        before = maybe_capture() if mode in ("launch", "switch") else None
        # new_window 只在为真时才传，保持对旧 Desktop.app 签名的兼容
        extra = {"new_window": True} if new_window else {}
        return with_after(get_desktop().app(mode, name, window_loc, window_size, **extra), before)

    @mcp.tool(
        name="ListWindows",
        description=(
            "List every open application window, front (most recently used) to back, including "
            "minimized ones on the taskbar, with window title, program name, handle and state. "
            "Browser tab enumeration is off by default. Set tabs=true to include tab titles."
        ),
        annotations=ToolAnnotations(
            title="ListWindows",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "ListWindows-Tool", run_sync_in_thread=False)
    def list_windows_tool(tabs: bool | str = False, ctx: Context = None) -> str:
        windows = app_windows.list_app_windows()
        tab_map = {}
        if as_bool(tabs, "tabs"):
            tab_map = {w.handle: app_windows.browser_tabs(w.handle) for w in windows if w.is_browser}
        return app_windows.format_windows(windows, tab_map)
