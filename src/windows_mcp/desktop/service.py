from windows_mcp.desktop.utils import (
    as_bool,
    resolve_known_folder_guid_path,
)
from windows_mcp.powershell.utils import ps_quote
from windows_mcp.powershell import PowerShellExecutor
from windows_mcp.vdm.core import (
    get_all_desktops,
    get_current_desktop,
    is_window_on_current_desktop,
)
from windows_mcp.desktop.views import DesktopState, Window, Browser, Status, Size, Display
from windows_mcp.tree.views import BoundingBox, TreeElementNode, TreeState, SemanticNode
from PIL import ImageFont, ImageDraw, Image
from windows_mcp.tree.service import Tree
from windows_mcp.desktop import screenshot as screenshot_capture
from windows_mcp.desktop.control import ControlBlocked, get_controller
from windows_mcp.desktop import flash_overlay
from windows_mcp.desktop.window_filter import is_fully_covered, should_skip_window
from windows_mcp.desktop import clipboard_paste
from windows_mcp.infrastructure import safe_get
from windows_mcp.desktop import control_overlay
from windows_mcp.desktop import app_windows
from urllib.parse import urljoin
from locale import getpreferredencoding
from typing import Literal
from markdownify import markdownify
from fuzzywuzzy import process
from time import sleep, time, perf_counter
from psutil import Process
import math
import win32process
import win32gui
import win32con
import requests
import logging
import random
import ctypes
from ctypes import wintypes
import csv
import os
import io

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

import windows_mcp.uia as uia  # noqa: E402

# Key name aliases for shortcut keys that differ from UIA SpecialKeyNames
_KEY_ALIASES = {
    "backspace": "Back",
    "capslock": "Capital",
    "scrolllock": "Scroll",
    "windows": "Win",
    "command": "Win",
    "option": "Alt",
}


def _snapshot_profile_enabled() -> bool:
    value = os.getenv("WINDOWS_MCP_PROFILE_SNAPSHOT", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


# 开始菜单程序列表的缓存时长（秒）。列表很少变，找不到时会强制刷新一次
_APPS_CACHE_SECONDS = 300.0

# 系统自带应用的英文名 -> AppID。中文系统的开始菜单里只有“记事本”等本地化名称，
# 模型说 “Notepad” 时模糊匹配会选中 Notepad++；只在该 AppID 确实在开始菜单里时才生效
_INBOX_ALIASES = {
    "notepad": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
    "calculator": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
    "paint": "Microsoft.Paint_8wekyb3d8bbwe!App",
    "terminal": "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App",
    "windows terminal": "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App",
    "snipping tool": "Microsoft.ScreenSketch_8wekyb3d8bbwe!App",
    "photos": "Microsoft.Windows.Photos_8wekyb3d8bbwe!App",
    "settings": "windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel",
    "file explorer": "Microsoft.Windows.Explorer",
    "explorer": "Microsoft.Windows.Explorer",
    "control panel": "Microsoft.Windows.ControlPanel",
    "clock": "Microsoft.WindowsAlarms_8wekyb3d8bbwe!App",
    "camera": "Microsoft.WindowsCamera_8wekyb3d8bbwe!App",
}


def _apps_folder_in_process() -> dict[str, str]:
    """进程内用 Shell.Application 读开始菜单程序 {小写显示名: AppID 或路径}。

    失败返回空字典，由调用方退回 PowerShell。
    """
    try:
        import pythoncom
    except Exception:
        return {}

    def read() -> dict[str, str]:
        # COM 对象只活在这个函数里，返回前全部释放，之后才能 CoUninitialize
        import win32com.client

        shell = win32com.client.Dispatch("Shell.Application")
        folder = shell.NameSpace("shell:::{4234d49b-0245-4df3-b780-3893943456e1}")
        if folder is None:
            return {}
        return {
            item.Name.lower(): item.Path for item in folder.Items() if item.Name and item.Path
        }

    initialized = False
    try:
        try:
            pythoncom.CoInitialize()  # 已初始化时返回 S_FALSE，同样要配对释放
            initialized = True
        except pythoncom.com_error:
            pass  # 线程已按别的套间模式初始化过 COM：照样可用，但这次不算我们初始化的
        return read()
    except Exception:
        logger.debug("Reading AppsFolder in process failed", exc_info=True)
        return {}
    finally:
        if initialized:
            pythoncom.CoUninitialize()


# shellapi.h 的 SEE_MASK_NOASYNC（pywin32 的 shellcon 里没有这个名字）
_SEE_MASK_NOASYNC = 0x00000100


def _shell_execute(target: str) -> int:
    """进程内 ShellExecuteEx 启动程序、快捷方式或 shell:AppsFolder\\<AppID>。

    上游每次用 Start-Process 都要起一个 PowerShell（1~2 s）。返回新进程号，拿不到（如打包应用）为 0；
    启动失败抛出 pywintypes.error。调用线程（UIA 专用线程）没有消息循环，按微软要求加 SEE_MASK_NOASYNC。
    """
    from win32com.shell import shell, shellcon

    info = shell.ShellExecuteEx(
        fMask=shellcon.SEE_MASK_NOCLOSEPROCESS | shellcon.SEE_MASK_FLAG_NO_UI | _SEE_MASK_NOASYNC,
        lpFile=target,
        nShow=win32con.SW_SHOWNORMAL,
    )
    handle = info.get("hProcess")
    if not handle:
        return 0
    try:
        return win32process.GetProcessId(handle)
    finally:
        handle.Close()


class _InputThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("active", wintypes.HWND), ("focus", wintypes.HWND),
        ("capture", wintypes.HWND), ("menu", wintypes.HWND),
        ("move", wintypes.HWND), ("caret", wintypes.HWND),
        ("rect", wintypes.RECT),
    ]


def _type_target_ready(loc) -> int | None:
    """仅当点击点已在当前键盘焦点窗口内，且桌面没有菜单或拖动时缩短等待。"""
    try:
        hit = win32gui.WindowFromPoint(tuple(loc))
        info = _InputThreadInfo()
        info.size = ctypes.sizeof(info)
        if not hit or not ctypes.windll.user32.GetGUIThreadInfo(0, ctypes.byref(info)):
            return None
        # 闪烁的插入点是输入框的正常状态。
        if (info.flags & ~win32con.GUI_CARETBLINKING or info.capture or info.menu
                or info.move or hit != info.focus):
            return None
        root = win32gui.GetAncestor(hit, win32con.GA_ROOT)
        if root == info.active == win32gui.GetForegroundWindow() and win32gui.IsWindowEnabled(hit):
            return hit
    except (OSError, win32gui.error, AttributeError, TypeError):
        pass
    return None


def _escape_text_for_sendkeys(text: str) -> str:
    """Escape special characters so uia.SendKeys types them correctly."""
    result = []
    for ch in text:
        if ch == "{":
            result.append("{{}")
        elif ch == "}":
            result.append("{}}")
        elif ch == "\n":
            result.append("{Enter}")
        elif ch == "\t":
            result.append("{Tab}")
        elif ch == "\r":
            continue
        else:
            result.append(ch)
    return "".join(result)


class Desktop:
    def __init__(self):
        self.encoding = getpreferredencoding()
        self.tree = Tree(self)
        self.desktop_state = None

    def get_state(
        self,
        use_annotation: bool | str = True,
        use_vision: bool | str = False,
        use_dom: bool | str = False,
        use_ui_tree: bool | str = True,
        as_bytes: bool | str = False,
        scale: float = 1.0,
        grid_lines: tuple[int, int] | None = None,
        display_indices: list[int] | None = None,
        region: list[int] | tuple[int, ...] | None = None,
        max_image_size: Size | None = None,
        words: bool = True,
    ) -> DesktopState:
        use_annotation = use_annotation is True or (
            isinstance(use_annotation, str) and use_annotation.lower() == "true"
        )
        use_vision = use_vision is True or (
            isinstance(use_vision, str) and use_vision.lower() == "true"
        )
        use_dom = use_dom is True or (isinstance(use_dom, str) and use_dom.lower() == "true")
        use_ui_tree = use_ui_tree is True or (
            isinstance(use_ui_tree, str) and use_ui_tree.lower() == "true"
        )
        as_bytes = as_bytes is True or (isinstance(as_bytes, str) and as_bytes.lower() == "true")

        if use_dom and not use_ui_tree:
            raise ValueError("use_dom=True requires use_ui_tree=True")

        start_time = time()
        profile_enabled = _snapshot_profile_enabled()
        profile_started_at = perf_counter()
        stage_started_at = profile_started_at
        desktop_context_ms = 0.0
        tree_capture_ms = 0.0
        region_filter_ms = 0.0
        screenshot_capture_ms = 0.0
        screenshot_resize_ms = 0.0
        state_build_ms = 0.0
        displays = self.get_displays()
        available_displays = [self._display_to_view(display) for display in displays]
        region_rect = self.parse_region_selection(region)
        capture_rect = (
            region_rect
            if region_rect is not None
            else (
                self.get_display_union_rect(display_indices, displays) if display_indices else None
            )
        )
        screenshot_region = self._rect_to_bounding_box(capture_rect) if capture_rect else None

        # Fast path for Screenshot tool (use_ui_tree=False): skip window enumeration.
        # UIAutomation calls (get_controls_handles / get_windows / get_active_window)
        # can hang when an app is launching and not responding to WM messages.
        if use_ui_tree:
            controls_handles = self.get_controls_handles()  # Taskbar,Program Manager,Apps, Dialogs
            windows, windows_handles = self.get_windows(controls_handles=controls_handles)  # Apps
            active_window = self.get_active_window(windows=windows)  # Active Window
            active_window_handle = active_window.handle if active_window else None
        else:
            controls_handles = set()
            windows = []
            windows_handles = set()
            active_window = None
            active_window_handle = None

        cursor_position = self.get_cursor_location()

        try:
            active_desktop = get_current_desktop()
            all_desktops = get_all_desktops()
        except RuntimeError:
            active_desktop = {
                "id": "00000000-0000-0000-0000-000000000000",
                "name": "Default Desktop",
            }
            all_desktops = [active_desktop]

        if active_window is not None and active_window in windows:
            windows.remove(active_window)

        if profile_enabled:
            desktop_context_ms = (perf_counter() - stage_started_at) * 1000
            stage_started_at = perf_counter()

        logger.debug(f"Active window: {active_window or 'No Active Window Found'}")
        logger.debug(f"Windows: {windows}")

        if use_ui_tree:
            other_windows_handles = set(controls_handles - windows_handles)
            if active_window_handle is not None:
                other_windows_handles.discard(active_window_handle)
            # “其他”窗口（对话框、被模态框禁用的主窗口等）被完全挡住时不遍历：看不见也点不到，
            # 却要花整棵控件树的时间
            other_windows_handles = {h for h in other_windows_handles if not is_fully_covered(h)}
            tree_active_window_handle = active_window_handle
            if screenshot_region:
                active_window_in_region = (
                    self._filter_window_to_region(active_window, screenshot_region) is not None
                )
                tree_active_window_handle = (
                    active_window_handle if active_window_in_region else None
                )
                other_windows_handles.update(
                    window.handle
                    for window in windows
                    if self._filter_window_to_region(window, screenshot_region) is not None
                )
            tree_state = self.tree.get_state(
                tree_active_window_handle, list(other_windows_handles), use_dom=use_dom, words=words
            )
        else:
            root_box = screenshot_region or self.tree.screen_box
            tree_state = TreeState(
                status=True,
                root_node=TreeElementNode(
                    name="Desktop",
                    control_type="PaneControl",
                    bounding_box=root_box,
                    center=root_box.get_center(),
                    window_name="Desktop",
                    metadata={},
                ),
            )

        if profile_enabled:
            tree_capture_ms = (perf_counter() - stage_started_at) * 1000
            stage_started_at = perf_counter()

        if screenshot_region:
            active_window = self._filter_window_to_region(active_window, screenshot_region)
            windows = self._filter_windows_to_region(windows, screenshot_region)
            if use_ui_tree:
                tree_state = self._filter_tree_state_to_region(tree_state, screenshot_region)
            if cursor_position and not self._point_in_region(cursor_position, screenshot_region):
                cursor_position = None

        if profile_enabled:
            region_filter_ms = (perf_counter() - stage_started_at) * 1000
            stage_started_at = perf_counter()

        screenshot_original_size = None
        applied_scale = None
        if use_vision:
            if use_annotation:
                nodes = tree_state.interactive_nodes
                screenshot = self.get_annotated_screenshot(
                    nodes=nodes,
                    cursor_pos=cursor_position,
                    grid_lines=grid_lines,
                    capture_rect=capture_rect,
                )
            else:
                screenshot = self.get_screenshot(capture_rect=capture_rect)

            screenshot_original_size = Size(width=screenshot.width, height=screenshot.height)

            if profile_enabled:
                screenshot_capture_ms = (perf_counter() - stage_started_at) * 1000
                stage_started_at = perf_counter()

            if max_image_size:
                scale_width = (
                    max_image_size.width / screenshot.width
                    if screenshot.width > max_image_size.width
                    else 1.0
                )
                scale_height = (
                    max_image_size.height / screenshot.height
                    if screenshot.height > max_image_size.height
                    else 1.0
                )
                scale = min(scale, scale_width, scale_height)

            applied_scale = scale
            if scale != 1.0:
                screenshot = screenshot.resize(
                    (int(screenshot.width * scale), int(screenshot.height * scale)),
                    Image.LANCZOS,
                )

            if profile_enabled:
                screenshot_resize_ms = (perf_counter() - stage_started_at) * 1000
                stage_started_at = perf_counter()

            if as_bytes:
                buffered = io.BytesIO()
                screenshot.save(buffered, format="PNG", optimize=True, compress_level=6)
                screenshot = buffered.getvalue()
                buffered.close()
        else:
            screenshot = None

        self.desktop_state = DesktopState(
            active_window=active_window,
            windows=windows,
            active_desktop=active_desktop,
            all_desktops=all_desktops,
            screenshot=screenshot,
            cursor_position=cursor_position,
            screenshot_original_size=screenshot_original_size,
            screenshot_scale=applied_scale,
            screenshot_region=screenshot_region,
            screenshot_displays=display_indices,
            available_displays=available_displays,
            tree_state=tree_state,
            screenshot_backend=getattr(self, "_last_screenshot_backend", None)
            if use_vision
            else None,
            capture_sec=time() - start_time,
        )
        if profile_enabled:
            state_build_ms = (perf_counter() - stage_started_at) * 1000
            total_profile_ms = (perf_counter() - profile_started_at) * 1000
            logger.info(
                "Snapshot profile: desktop_context_ms=%.1f tree_capture_ms=%.1f region_filter_ms=%.1f screenshot_capture_ms=%.1f screenshot_resize_ms=%.1f state_build_ms=%.1f total_ms=%.1f use_vision=%s use_dom=%s use_ui_tree=%s use_annotation=%s displays=%s",
                desktop_context_ms,
                tree_capture_ms,
                region_filter_ms,
                screenshot_capture_ms,
                screenshot_resize_ms,
                state_build_ms,
                total_profile_ms,
                use_vision,
                use_dom,
                use_ui_tree,
                use_annotation,
                display_indices,
            )
        # Log the time taken to capture the state
        end_time = time()
        logger.info(f"Desktop State capture took {end_time - start_time:.2f} seconds")
        return self.desktop_state

    def get_window_status(self, control: uia.Control) -> Status:
        if uia.IsIconic(control.NativeWindowHandle):
            return Status.MINIMIZED
        elif uia.IsZoomed(control.NativeWindowHandle):
            return Status.MAXIMIZED
        elif uia.IsWindowVisible(control.NativeWindowHandle):
            return Status.NORMAL
        else:
            return Status.HIDDEN

    def get_cursor_location(self) -> tuple[int, int]:
        return uia.GetCursorPos()

    def get_apps_from_start_menu(self, refresh: bool = False) -> dict[str, str]:
        """Get installed apps {lowercase display name: AppID or path}.

        先在进程内读 AppsFolder，失败再走上游的 PowerShell；结果缓存 _APPS_CACHE_SECONDS 秒。
        """
        cached = getattr(self, "_apps_cache", None)
        if not refresh and cached is not None and perf_counter() - cached[0] < _APPS_CACHE_SECONDS:
            return cached[1]
        apps = _apps_folder_in_process()
        if apps:
            # 别名（只补不覆盖开始菜单显示名）：快捷方式文件名多是英文名（0.03 s）；系统自带应用的英文名
            # 只在对应 AppID 确实在列表里时才加（中文系统上 “Notepad” 否则会模糊匹配到 Notepad++）
            installed = set(apps.values())
            extra = {k: v for k, v in _INBOX_ALIASES.items() if v in installed}
            extra.update(
                (k, v)
                for k, v in self._get_apps_from_shortcuts().items()
                if "uninstall" not in k and "卸载" not in k  # 卸载快捷方式不能被模糊匹配选中
            )
            for key, value in extra.items():  # 开始菜单显示名排在前面，模糊匹配同分时优先
                apps.setdefault(key, value)
        else:
            apps = self._get_apps_via_powershell()
        aliases = getattr(self, "_apps_aliases", None)
        if aliases and aliases[1]:
            for key, value in aliases[1].items():
                apps.setdefault(key, value)
        self._apps_cache = (perf_counter(), apps)
        return apps

    def _get_apps_via_powershell(self) -> dict[str, str]:
        """Get installed apps. Tries Get-StartApps first, falls back to shortcut scanning."""
        command = "Get-StartApps | ConvertTo-Csv -NoTypeInformation"
        apps_info, status = PowerShellExecutor.execute_command(command)

        apps: dict[str, str] = {}
        if status == 0 and apps_info and apps_info.strip():
            try:
                reader = csv.DictReader(io.StringIO(apps_info.strip()))
                apps = {
                    row.get("Name", "").lower(): row.get("AppID", "")
                    for row in reader
                    if row.get("Name") and row.get("AppID")
                }
            except Exception as e:
                logger.warning(f"Error parsing Get-StartApps output: {e}")

        if not apps:
            # Fallback: scan Start Menu shortcut folders (works on all Windows versions)
            logger.info("Get-StartApps unavailable, falling back to Start Menu folder scan")
            apps = self._get_apps_from_shortcuts()

        # AppsFolder supplies the display name rendered for the current Windows locale.
        for name, appid in self._get_apps_folder_display_names().items():
            apps.setdefault(name, appid)
        return apps

    def _get_apps_folder_display_names(self) -> dict[str, str]:
        """Return localized Start Menu display names mapped to AppUserModelIDs."""
        command = (
            "(New-Object -ComObject Shell.Application)."
            "NameSpace('shell:::{4234d49b-0245-4df3-b780-3893943456e1}').Items() "
            "| Select-Object Name,@{n='AppID';e={$_.Path}} | ConvertTo-Csv -NoTypeInformation"
        )
        apps_info, status = PowerShellExecutor.execute_command(command)

        if status == 0 and apps_info and apps_info.strip():
            try:
                reader = csv.DictReader(io.StringIO(apps_info.strip()))
                return {
                    row.get("Name", "").lower(): row.get("AppID", "")
                    for row in reader
                    if row.get("Name") and row.get("AppID")
                }
            except Exception as e:
                logger.warning(f"Error parsing AppsFolder display names: {e}")
        return {}

    def _get_apps_from_shortcuts(self) -> dict[str, str]:
        """Scan Start Menu folders for .lnk shortcuts as a fallback for Get-StartApps."""
        import glob

        apps = {}
        start_menu_paths = [
            os.path.join(
                os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
                r"Microsoft\Windows\Start Menu\Programs",
            ),
            os.path.join(
                os.environ.get("APPDATA", ""),
                r"Microsoft\Windows\Start Menu\Programs",
            ),
        ]
        for base_path in start_menu_paths:
            if not os.path.isdir(base_path):
                continue
            for lnk_path in glob.glob(os.path.join(base_path, "**", "*.lnk"), recursive=True):
                name = os.path.splitext(os.path.basename(lnk_path))[0].lower()
                if name and name not in apps:
                    apps[name] = lnk_path
        return apps

    def execute_command(
        self, command: str, timeout: int = 10, shell: str | None = None
    ) -> tuple[str, int]:
        return PowerShellExecutor.execute_command(command, timeout, shell)

    def is_window_browser(self, node: uia.Control):
        """Give any node of the app and it will return True if the app is a browser, False otherwise."""
        try:
            process = Process(node.ProcessId)
            return Browser.has_process(process.name())
        except Exception:
            return False

    def _find_window_by_name(
        self, name: str, refresh_state: bool = False
    ) -> tuple["Window | None", str]:
        """Find a window by fuzzy name match. Returns (window, error_msg).
        If the returned window is None, error_msg describes the failure reason.

        不再先做整屏 get_state（带控件树，1.5 s 以上，还要求先 Snapshot），改用 Win32 现取
        应用窗口列表（约 10 ms），按标题、程序名、浏览器标签页名、模糊匹配的顺序找
        （见 desktop/app_windows.find_target）；命中标签页时返回的窗口带 .tab。
        refresh_state 只为兼容保留：列表每次都是现取的。
        """
        windows = app_windows.list_app_windows()
        if not windows:
            return None, "No windows found on the desktop."
        target = app_windows.find_target(
            name, windows, lambda window: app_windows.browser_tabs(window.handle)
        )
        if target is None:
            listing = "; ".join(f'"{w.name}" ({w.process})' for w in windows[:12])
            return None, (
                f"No open window or browser tab matches {name!r}. Open windows: {listing}. "
                "Call ListWindows to see browser tabs, or App(mode='launch') to start the program."
            )
        return target, ""

    def resize_app(
        self, name: str | None = None, size: tuple[int, int] = None, loc: tuple[int, int] = None
    ) -> tuple[str, int]:
        if name is not None:
            target_window, error = self._find_window_by_name(name, refresh_state=True)
            if target_window is None:
                return error, 1
        else:
            # If no name provided, try to resize the active window
            target_window = self.desktop_state.active_window if self.desktop_state else None

            if target_window is None:
                return "No active window found", 1

        # target_window is guaranteed to be non-None here
        if target_window.status == Status.MINIMIZED:
            return f"{target_window.name} is minimized", 1
        elif target_window.status == Status.MAXIMIZED:
            return f"{target_window.name} is maximized", 1
        else:
            window_control = uia.ControlFromHandle(target_window.handle)
            if loc is None:
                x = window_control.BoundingRectangle.left
                y = window_control.BoundingRectangle.top
                loc = (x, y)
            if size is None:
                width = window_control.BoundingRectangle.width()
                height = window_control.BoundingRectangle.height()
                size = (width, height)
            x, y = loc
            width, height = size
            window_control.MoveWindow(x, y, width, height)
            return (f"{target_window.name} resized to {width}x{height} at {x},{y}.", 0)

    def app(
        self,
        mode: Literal["launch", "switch", "resize"],
        name: str | None = None,
        loc: tuple[int, int] | None = None,
        size: tuple[int, int] | None = None,
        new_window: bool = False,
    ):
        match mode:
            case "launch":
                # 用户的软件多半已经开着（浏览器里也登录好了），先切到现成的窗口，
                # 不再另开一个；明确要新实例时传 new_window=True
                if not new_window:
                    reused = self._switch_to_running_app(name)
                    if reused is not None:
                        return reused
                # 上游用 WindowControl(ProcessId=pid).Exists()，但比较函数不看 ProcessId，
                # 任何窗口都算命中，没等新窗口出现就报成功；兜底的 RegexName 又从桌面根节点无限深度
                # 遍历，超时也不准。改为启动前记下已有窗口，之后只用 Win32 枚举顶层窗口，
                # 等“新出现的、属于新进程或标题含程序名”的窗口，严格遵守超时。
                before = set(self._visible_top_level_windows())
                response, status, pid = self.launch_app(name)
                if status != 0:
                    # 启动失败要报错（上游当成功文字返回），Batch 才会停下而不是接着往别的窗口里输入
                    raise ValueError(response or f"Failed to launch {name}.")
                names = [name, getattr(self, "_last_launched_app_name", "") or ""]
                if self._wait_for_new_window(before, pid, names, timeout=10.0):
                    return f"{name} launched."
                return f"Launching {name} sent, but window not detected yet."
            case "resize":
                response, status = self.resize_app(name=name, size=size, loc=loc)
                if status != 0:
                    return response
                else:
                    return response
            case "switch":
                response, status = self.switch_app(name)
                if status != 0:
                    raise ValueError(response)
                else:
                    return response

    @staticmethod
    def _visible_top_level_windows() -> dict[int, tuple[int, str]]:
        """当前可见的顶层窗口 {句柄: (进程号, 标题)}；只用 Win32，不做 UIA 遍历。"""
        found: dict[int, tuple[int, str]] = {}

        def collect(hwnd, _):
            try:
                if win32gui.IsWindowVisible(hwnd) and not should_skip_window(hwnd):
                    _, owner = win32process.GetWindowThreadProcessId(hwnd)
                    found[hwnd] = (owner, win32gui.GetWindowText(hwnd))
            except Exception:
                pass  # 窗口在枚举途中关闭等情况，忽略
            return True

        win32gui.EnumWindows(collect, None)
        return found

    def _wait_for_new_window(
        self, before: set[int], pid: int, names: list[str], timeout: float = 10.0
    ) -> bool:
        """等启动后新出现的窗口：属于新进程（pid>0 时），或标题包含程序名；启动前已有的窗口不算。"""
        needles = [n.casefold() for n in names if n and n.strip()]
        deadline = perf_counter() + timeout
        while True:
            for hwnd, (owner, title) in self._visible_top_level_windows().items():
                if hwnd in before:
                    continue
                if pid > 0 and owner == pid:
                    return True
                folded = title.casefold()
                if folded and any(needle in folded for needle in needles):
                    return True
            if perf_counter() >= deadline:
                return False
            sleep(0.25)

    def _check_app_exists(self, app_id: str) -> bool:
        """Check if an app with the given AppID exists in shell:AppsFolder."""
        safe_app_id = ps_quote(app_id)
        command = (
            f"$folder = (New-Object -ComObject Shell.Application).NameSpace('shell:AppsFolder'); "
            f"if ($folder) {{ [bool]$folder.ParseName({safe_app_id}) }} else {{ $false }}"
        )
        response, status = PowerShellExecutor.execute_command(command)
        return status == 0 and response.strip().lower() == "true"

    @staticmethod
    def _pick_start_app(name: str, apps_map: dict[str, str]) -> tuple[str, str] | None:
        """先找名字完全相同的，再模糊匹配（>= 70 分）。"""
        key = name.strip().casefold()
        if apps_map.get(key):
            return key, apps_map[key]
        matched_app = process.extractOne(name, apps_map.keys(), score_cutoff=70)
        if matched_app is None or not apps_map.get(matched_app[0]):
            return None
        return matched_app[0], apps_map[matched_app[0]]

    def _match_start_app(self, name: str, allow_slow: bool = True) -> tuple[str, str] | None:
        """开始菜单里与 name 匹配的程序 (小写显示名, AppID 或路径)。

        找不到时（可能是刚装的程序）刷新列表再找一次（10 秒内刚读过就不重读）；仍找不到且
        allow_slow 时，补查一次 PowerShell 的别名来源（约 3 s，结果缓存 _APPS_CACHE_SECONDS 秒后可再查）。
        启动前的“是否已开着”检查传 allow_slow=False，不为它多等 3 s。
        """
        apps_map = self.get_apps_from_start_menu()
        picked = self._pick_start_app(name, apps_map)
        cached = getattr(self, "_apps_cache", None)
        if picked is None and (cached is None or perf_counter() - cached[0] > 10.0):
            apps_map = self.get_apps_from_start_menu(refresh=True)
            picked = self._pick_start_app(name, apps_map)
        aliases = getattr(self, "_apps_aliases", None)
        stale = aliases is None or perf_counter() - aliases[0] > _APPS_CACHE_SECONDS
        if picked is None and allow_slow and stale:
            self._apps_aliases = (perf_counter(), self._get_apps_via_powershell())
            apps_map = dict(apps_map)
            for key, value in self._apps_aliases[1].items():
                apps_map.setdefault(key, value)
            self._apps_cache = (perf_counter(), apps_map)
            picked = self._pick_start_app(name, apps_map)
        return picked

    def launch_app(self, name: str) -> tuple[str, int, int]:
        matched = self._match_start_app(name)
        if matched is None:
            return (f"{name} not found in start menu.", 1, 0)
        app_name, appid = matched
        # 记下开始菜单里匹配到的名字（如 Notepad→记事本），等窗口时也按它匹配标题
        self._last_launched_app_name = app_name

        # 进程内 ShellExecuteEx 启动，不再每次起 PowerShell 跑 Start-Process；
        # AppID 来自开始菜单列表本身，不必再像上游那样单独查一次它是否存在
        if os.path.exists(appid) or "\\" in appid:
            target = resolve_known_folder_guid_path(appid)
        else:
            target = f"shell:AppsFolder\\{appid}"
        get_controller().checkpoint_current()  # 读开始菜单期间用户接管了就不再启动
        try:
            pid = _shell_execute(target)
        except Exception as e:
            return (f"Failed to launch {name}: {e}", 1, 0)
        return "", 0, pid

    def _switch_to_running_app(self, name: str) -> str | None:
        """程序已有窗口开着就切过去并返回说明；没开着返回 None（由调用方去启动）。"""
        matched = self._match_start_app(name, allow_slow=False)  # 只为判断是否已开着，不多等 3 s
        display, appid = matched if matched else (name, "")
        hits = app_windows.running_windows(app_windows.list_app_windows(), display, appid)
        if not hits:
            return None
        target = hits[0]
        response, status = self._activate_window(target)
        if status != 0:
            # 报错而不是返回文字：Batch 里后续步骤不能往别的窗口里输入
            raise ValueError(
                f"{name} is already open (\"{target.name}\") but could not be brought to "
                f"the front: {response}"
            )
        others = ""
        if len(hits) > 1:
            others = " Other open windows of it: " + "; ".join(f'"{w.name}"' for w in hits[1:4]) + "."
        return (
            f"{name} was already open, so no new instance was started. {response}{others} "
            "(Pass new_window=true to start another instance.)"
        )

    def _activate_window(self, window) -> tuple[str, int]:
        """把窗口切到前台（最小化先还原）并确认它真的成了前台窗口。"""
        target_handle = window.handle
        was_minimized = uia.IsIconic(target_handle)
        get_controller().checkpoint_current()  # 用户已接管就不再切窗口
        self.bring_window_to_top(target_handle)
        # Windows can deny activation without raising; verify the foreground HWND.
        deadline = perf_counter() + 1.0
        while win32gui.GetForegroundWindow() != target_handle:
            if perf_counter() >= deadline:
                return (
                    f"Failed to bring {window.name} to the foreground within 1 second.",
                    1,
                )
            sleep(0.05)
        if was_minimized:
            return f"Restored {window.name} from minimized and switched to it.", 0
        return f"Switched to {window.name} window.", 0

    @staticmethod
    def _show_tab(tab) -> tuple[str, int]:
        """switch 命中浏览器标签页时，把它切到前面，返回 (说明, 状态)；选不中算失败。"""
        if tab.selected:
            return f'Its tab "{tab.name}" is already shown.', 0
        if app_windows.select_tab(tab):
            return f'Switched to its tab "{tab.name}".', 0
        try:
            rect = tab.element.CurrentBoundingRectangle
            point = f" at ({(rect.left + rect.right) // 2},{(rect.top + rect.bottom) // 2})"
        except Exception:
            point = ""
        return f'Could not select its tab "{tab.name}" automatically; click the tab{point}.', 1

    def switch_app(self, name: str):
        try:
            window, error = self._find_window_by_name(name)
            if window is None:
                return error, 1
            content, status = self._activate_window(window)
            tab = getattr(window, "tab", None)  # 命中的是浏览器标签页
            if status == 0 and tab is not None:
                tab_text, status = self._show_tab(tab)
                content += " " + tab_text
            return content, status
        except ControlBlocked:
            raise  # 用户接管要原样交给门控/Batch，不能变成普通的“切换失败”
        except Exception as e:
            return (f"Error switching app: {str(e)}", 1)

    def bring_window_to_top(self, target_handle: int):
        if not win32gui.IsWindow(target_handle):
            raise ValueError("Invalid window handle")

        self._bring_window_to_top_once(target_handle)
        if win32gui.GetForegroundWindow() == target_handle:
            return
        # 前台锁兜底：系统只让“最后产生输入的进程”抢前台。挂接输入队列不成时（例如前台是
        # 管理员权限窗口，AttachThreadInput 被拒），注入一个位移为 0 的鼠标移动，让本进程成为
        # 最后的输入来源，再试一次。直接调用在
        # 前台锁下失败，这样做能成功，而且光标不动、不发任何按键。不用“按一下 Alt”：单按 Alt
        # 会让同线程的窗口进入菜单模式，紧接着的按键全被菜单吞掉。
        try:
            uia.mouse_event(uia.MouseEventFlag.Move, 0, 0, 0, 0)
            uia.SetForegroundWindow(target_handle)
            uia.BringWindowToTop(target_handle)
        except Exception as e:
            logger.exception(f"Failed to bring window to top: {e}")

    def _bring_window_to_top_once(self, target_handle: int):
        # SetForegroundWindow/BringWindowToTop 用 uia 里返回布尔值的版本：pywin32 的版本
        # 失败时会抛异常，后面的步骤和兜底就都跳过了。
        try:
            if win32gui.IsIconic(target_handle):
                win32gui.ShowWindow(target_handle, win32con.SW_RESTORE)

            foreground_handle = win32gui.GetForegroundWindow()

            # Validate both handles before proceeding
            if not win32gui.IsWindow(foreground_handle):
                # No valid foreground window, just try to set target as foreground
                uia.SetForegroundWindow(target_handle)
                uia.BringWindowToTop(target_handle)
                return

            # We attach our own thread (current_tid) to both the foreground and
            # target window threads to make focus change succeed.
            #
            # Simply attaching foreground_thread to target_thread is not sufficient:
            # SetForegroundWindow is called from our MCP thread, and Windows requires
            # the calling process to satisfy the "received the last input event"
            # criterion. Without attaching current_tid, the system may only bring the
            # target window to the front but refuse to transfer keyboard
            # focus, causing subsequent keyboard input to remain in the previous window.
            #
            # By attaching current_tid to both threads, our thread shares
            # their input state and inherits that eligibility, allowing the system to
            # grant the focus switch.
            foreground_thread, _ = win32process.GetWindowThreadProcessId(foreground_handle)
            target_thread, _ = win32process.GetWindowThreadProcessId(target_handle)
            current_tid = ctypes.windll.kernel32.GetCurrentThreadId()

            if not foreground_thread or not target_thread or foreground_thread == target_thread:
                uia.SetForegroundWindow(target_handle)
                uia.BringWindowToTop(target_handle)
                return

            ctypes.windll.user32.AllowSetForegroundWindow(-1)

            attached_threads = []
            try:
                for thread in (foreground_thread, target_thread):
                    if thread and thread != current_tid:
                        try:
                            win32process.AttachThreadInput(current_tid, thread, True)
                            attached_threads.append(thread)
                        except Exception as e:
                            # AttachThreadInput fails with Access Denied for elevated
                            # processes (e.g. Settings, Task Manager). Skip the attach
                            # and still attempt SetForegroundWindow below.
                            logger.debug(
                                f"AttachThreadInput failed for thread {thread} "
                                f"(likely elevated process), skipping: {e}"
                            )

                uia.SetForegroundWindow(target_handle)
                uia.BringWindowToTop(target_handle)

                win32gui.SetWindowPos(
                    target_handle,
                    win32con.HWND_TOP,
                    0,
                    0,
                    0,
                    0,
                    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW,
                )

            finally:
                for tid in reversed(attached_threads):
                    win32process.AttachThreadInput(current_tid, tid, False)

        except Exception as e:
            logger.exception(f"Failed to bring window to top: {e}")

    def get_coordinates_from_label(self, label: int) -> tuple[int, int]:
        tree_state = self.desktop_state.tree_state
        if label < 0:
            raise IndexError(f"Label {label} out of range")
        if label < len(tree_state.interactive_nodes):
            element_node = tree_state.interactive_nodes[label]
        else:
            scroll_idx = label - len(tree_state.interactive_nodes)
            if scroll_idx < len(tree_state.scrollable_nodes):
                element_node = tree_state.scrollable_nodes[scroll_idx]
            else:
                raise IndexError(f"Label {label} out of range")
        return element_node.center.x, element_node.center.y

    def get_coordinates_from_labels(self, labels: list[int]) -> list[tuple[int, int]]:
        """Resolve multiple UI element labels to screen coordinates in bulk."""
        tree_state = self.desktop_state.tree_state
        interactive_nodes = tree_state.interactive_nodes
        scrollable_nodes = tree_state.scrollable_nodes
        interactive_len = len(interactive_nodes)

        results = []
        for label in labels:
            if label < 0:
                raise IndexError(f"Label {label} out of range")
            if label < interactive_len:
                element_node = interactive_nodes[label]
            else:
                scroll_idx = label - interactive_len
                if scroll_idx < len(scrollable_nodes):
                    element_node = scrollable_nodes[scroll_idx]
                else:
                    raise IndexError(f"Label {label} out of range")
            results.append((element_node.center.x, element_node.center.y))
        return results

    @staticmethod
    def _validate_screen_point(x: int, y: int) -> None:
        """Reject a point no window can receive input at.

        SetCursorPos and absolute mouse events both clamp an out-of-range
        point to the nearest reachable pixel, so input aimed past the edge of
        the desktop lands somewhere else entirely while the tool still reports
        success. Bounds come from the virtual desktop rather than the primary
        monitor, so a secondary monitor left of or above the primary one keeps
        its legitimate negative coordinates.

        Raises:
            ValueError: If (x, y) falls outside the virtual desktop.
        """
        left, top, width, height = uia.GetVirtualScreenRect()
        right = left + width - 1
        bottom = top + height - 1
        if not (left <= x <= right and top <= y <= bottom):
            raise ValueError(
                f"Coordinates ({x},{y}) are outside the desktop bounds "
                f"x={left}..{right}, y={top}..{bottom}"
            )

    def click(self, loc: tuple[int, int] | list[int], button: str = "left", clicks: int = 1):
        owner = get_controller()
        owner.checkpoint_current()
        if isinstance(loc, list):
            x, y = loc[0], loc[1]
        else:
            x, y = loc
        self._validate_screen_point(x, y)
        if clicks == 0:
            owner.checkpoint_current()
            uia.SetCursorPos(x, y)
            return
        match button:
            case "left":
                if clicks >= 2:
                    dbl_wait = uia.GetDoubleClickTime() / 2000.0
                    for i in range(clicks):
                        owner.checkpoint_current()
                        uia.Click(x, y, waitTime=min(dbl_wait, 0.08) if i < clicks - 1 else 0.1)
                        owner.record_step_current()
                else:
                    owner.checkpoint_current()
                    uia.Click(x, y, waitTime=0.1)
                    owner.record_step_current()
            case "right":
                for _ in range(clicks):
                    owner.checkpoint_current()
                    uia.RightClick(x, y, waitTime=0.1)
                    owner.record_step_current()
            case "middle":
                for _ in range(clicks):
                    owner.checkpoint_current()
                    uia.MiddleClick(x, y, waitTime=0.1)
                    owner.record_step_current()

    # Strings longer than this typed via clipboard paste instead of
    # per-key SendKeys. SendKeys at high cadence loses keystrokes on
    # slower / loaded systems (Win11 VMs in particular) — observed
    # "hello from windows-mcp drive test" rendering as
    # "hello tttttttttttttttttttttttttt" on a 4-core Win11 VM. The
    # paste path is reliable because it bypasses the scan-code queue
    # entirely. Plain-text only; control chars route through SendKeys
    # so escape sequences ({Enter}, {Tab}, …) still work.
    _LONG_TEXT_PASTE_THRESHOLD = 20

    def type(
        self,
        loc: tuple[int, int],
        text: str,
        caret_position: Literal["start", "idle", "end"] = "idle",
        clear: bool | str = False,
        press_enter: bool | str = False,
    ):
        clear = as_bool(clear, "clear")
        press_enter = as_bool(press_enter, "press_enter")
        owner = get_controller()
        owner.checkpoint_current()
        x, y = loc
        self._validate_screen_point(x, y)
        # 有换行、制表等控制字符的输入可能主动切焦，沿用原节奏。
        target = None if any(ch in text for ch in "\r\n\t") else _type_target_ready(loc)
        uia.Click(x, y, waitTime=0.08 if target else 0.5)
        owner.record_step_current()
        if target and _type_target_ready(loc) != target:
            sleep(0.42)  # 点击后短暂切焦时补足原有的 0.5 秒，不重新点击。

        def before_key():
            owner.checkpoint_current()
            if target and _type_target_ready(loc) != target:
                raise RuntimeError("输入焦点已改变，后续按键已停止。请先查看已输入的内容。")

        if caret_position in ("start", "end"):
            before_key()
            uia.SendKeys("{Home}" if caret_position == "start" else "{End}", waitTime=0.05)
            owner.record_step_current()
        if clear:
            if not target:
                sleep(0.5)
            before_key()
            uia.SendKeys("{Ctrl}a", waitTime=0.05)
            owner.record_step_current()
            before_key()
            uia.SendKeys("{Back}", waitTime=0.05)
            owner.record_step_current()

        # 保持长文本粘贴门槛和剪贴板保护。短文本仍逐字检查接管并保留 40ms 字间隔。
        has_control_chars = any(c in text for c in ("\n", "\t", "{", "}"))
        pasted = False
        if len(text) >= self._LONG_TEXT_PASTE_THRESHOLD and not has_control_chars:
            before_key()
            pasted = self._paste_text(text, before_key) if target else self._paste_text(text)
        if not pasted:
            for index, ch in enumerate(text):
                before_key()
                wait = 0.05 if not target or index == len(text) - 1 else 0
                uia.SendKeys(_escape_text_for_sendkeys(ch), interval=0.04, waitTime=wait)
                owner.record_step_current()
        if press_enter:
            before_key()
            uia.SendKeys("{Enter}", waitTime=0.05)
            owner.record_step_current()

    def _paste_text(self, text: str, check_focus=None) -> bool:
        """Paste text via the clipboard, then restore the user's clipboard.

        Plain-text only — control chars (newlines, tabs, braces) need to
        route through SendKeys instead so escape sequences are honored.
        恢复时机和备份范围见 clipboard_paste：等目标程序真正读走剪贴板再恢复，
        并且图片、文件列表、富文本等格式原样还回去。
        返回 False 表示没用剪贴板（被占用或原内容太大），调用方改用逐字输入。
        """
        owner = get_controller()
        owner.checkpoint_current()

        def send_paste() -> None:
            # 备份剪贴板可能花时间，真正粘贴前再确认一次焦点。
            if check_focus is not None:
                check_focus()
            else:
                owner.checkpoint_current()
            uia.SendKeys("{Ctrl}v", waitTime=0.05)
            owner.record_step_current()

        return clipboard_paste.paste_text(text, send_paste)

    def scroll(
        self,
        loc: tuple[int, int] = None,
        type: Literal["horizontal", "vertical"] = "vertical",
        direction: Literal["up", "down", "left", "right"] = "down",
        wheel_times: int = 1,
    ) -> str | None:
        owner = get_controller()
        owner.checkpoint_current()
        if loc:
            self.move(loc)
        if type not in ("vertical", "horizontal"):
            return 'Invalid type. Use "horizontal" or "vertical".'
        horizontal = type == "horizontal"
        choices = ("left", "right") if horizontal else ("up", "down")
        if direction not in choices:
            return f'Invalid direction. Use "{choices[0]}" or "{choices[1]}".'
        wheel = uia.WheelUp if direction == choices[0] else uia.WheelDown
        try:
            if horizontal:
                owner.input_ledger.press(
                    "key:shift",
                    lambda: uia.PressKey(uia.Keys.VK_SHIFT, waitTime=0.05),
                    lambda: uia.ReleaseKey(uia.Keys.VK_SHIFT, waitTime=0.05),
                    lambda: owner.physical_key_down(uia.Keys.VK_SHIFT),
                )
            # 每格仍有 50 毫秒的间隔和接管检查，只在末格给界面留刷新时间。
            for index in range(wheel_times):
                owner.checkpoint_current()
                wheel(1, waitTime=0.05 if index == wheel_times - 1 else 0)
                owner.record_step_current()
        finally:
            if horizontal:
                owner.input_ledger.release("key:shift")
        return None

    def _normalize_drag_duration(self, duration: float | int | str | None) -> float | None:
        if duration is None:
            return None
        if isinstance(duration, bool):
            raise ValueError("duration must be a finite number of seconds")
        try:
            effective_duration = float(duration)
        except (TypeError, ValueError) as exc:
            raise ValueError("duration must be a finite number of seconds") from exc
        if not math.isfinite(effective_duration):
            raise ValueError("duration must be a finite number of seconds")
        if effective_duration < 0 or effective_duration > 10:
            raise ValueError("duration must be between 0 and 10 seconds")
        return effective_duration

    @staticmethod
    def _normalize_drag_point(value: object, name: str) -> tuple[int, int]:
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError(f"{name} must be a list or tuple of exactly 2 integers [x, y]")
        x, y = value
        if any(isinstance(item, bool) or not isinstance(item, int) for item in (x, y)):
            raise ValueError(f"{name} must contain exactly 2 integers")
        return x, y

    def drag(
        self,
        loc: tuple[int, int] | list[int],
        from_loc: tuple[int, int] | list[int] | None = None,
        duration: float | int | str | None = None,
    ) -> dict[str, object]:
        owner = get_controller()
        x, y = self._normalize_drag_point(loc, "loc")
        normalized_from_loc = (
            None if from_loc is None else self._normalize_drag_point(from_loc, "from_loc")
        )
        effective_duration = self._normalize_drag_duration(duration)
        owner.checkpoint_current()
        if normalized_from_loc is None:
            cx, cy = uia.GetCursorPos()
        else:
            cx, cy = normalized_from_loc
        owner.checkpoint_current()
        try:
            owner.input_ledger.press(
                "mouse:left",
                lambda: uia.PressMouse(cx, cy, waitTime=0.05),
                lambda: uia.ReleaseMouse(waitTime=0.05),
                lambda: owner.physical_mouse_down("left"),
            )
            owner.record_step_current()
            # Keep both the legacy drag and duration-based drag interruptible.
            steps = (
                max(1, min(80, max(abs(x - cx), abs(y - cy)) // 20))
                if effective_duration is None
                else max(1, min(200, math.ceil(effective_duration / 0.01)))
            )
            interval = 0.01 if effective_duration is None else effective_duration / steps
            for step in range(1, steps + 1):
                owner.checkpoint_current()
                uia.SetCursorPos(
                    cx + round((x - cx) * step / steps), cy + round((y - cy) * step / steps)
                )
                owner.record_step_current()
                if interval:
                    sleep(interval)
        finally:
            owner.input_ledger.release("mouse:left")
        return {"start": [cx, cy], "end": [x, y], "duration": effective_duration}

    def move(self, loc: tuple[int, int]):
        owner = get_controller()
        x, y = loc
        owner.checkpoint_current()
        cx, cy = uia.GetCursorPos()
        steps = max(1, min(80, max(abs(x - cx), abs(y - cy)) // 20))
        for step in range(1, steps + 1):
            owner.checkpoint_current()
            uia.SetCursorPos(cx + (x - cx) * step // steps, cy + (y - cy) * step // steps)
            owner.record_step_current()
            sleep(0.003)

    def shortcut(self, shortcut: str):
        owner = get_controller()
        owner.checkpoint_current()
        keys = shortcut.split("+")
        sendkeys_str = ""
        for key in keys:
            key = key.strip()
            if len(key) == 1:
                sendkeys_str += key
            else:
                name = _KEY_ALIASES.get(key.lower(), key)
                sendkeys_str += "{" + name + "}"
        # 保留组合键内部间隔，后续窗口变化由工具层观察。
        uia.SendKeys(sendkeys_str, interval=0.01, waitTime=0.06)
        owner.record_step_current()

    def multi_select(self, press_ctrl: bool | str = False, locs: list[tuple[int, int]] = []):
        owner = get_controller()
        owner.checkpoint_current()
        press_ctrl = press_ctrl is True or (
            isinstance(press_ctrl, str) and press_ctrl.lower() == "true"
        )
        try:
            if press_ctrl:
                owner.input_ledger.press(
                    "key:ctrl",
                    lambda: uia.PressKey(uia.Keys.VK_CONTROL, waitTime=0.05),
                    lambda: uia.ReleaseKey(uia.Keys.VK_CONTROL, waitTime=0.05),
                    lambda: owner.physical_key_down(uia.Keys.VK_CONTROL),
                )
            for loc in locs:
                owner.checkpoint_current()
                x, y = loc
                uia.Click(x, y, waitTime=0.2)
                owner.record_step_current()
                sleep(0.5)
        finally:
            if press_ctrl:
                owner.input_ledger.release("key:ctrl")

    def multi_edit(self, locs: list[tuple[int, int, str]]):
        for loc in locs:
            get_controller().checkpoint_current()
            x, y, text = loc
            self.type((x, y), text=text, clear=True)

    def scrape(self, url: str) -> str:
        current_url = url
        try:
            for _ in range(5):
                response = safe_get(current_url, timeout=10)
                if not response.is_redirect:
                    break
                current_url = urljoin(current_url, response.headers["Location"])
            else:
                raise ValueError("Too many redirects while fetching URL")
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            raise ValueError(f"HTTP error for {current_url}: {e}") from e
        except requests.exceptions.ConnectionError as e:
            raise ConnectionError(f"Failed to connect to {current_url}: {e}") from e
        except requests.exceptions.Timeout as e:
            raise TimeoutError(f"Request timed out for {current_url}: {e}") from e
        html = response.text
        content = markdownify(html=html)
        return content

    def is_overlay_window(self, element: uia.Control) -> bool:
        """Return True if the window is a decorative overlay rather than a real app window.

        "No children" alone is deliberately not enough. When UIA child
        enumeration degrades — as it does on Windows ARM64 under x86-emulated
        Python — every window looks childless, and treating that as an overlay
        filters out the entire desktop and leaves the caller blind. A real app
        window always has a title, so require both signals.
        """
        name = element.Name.strip()
        if "Overlay" in name:
            return True
        return not name and len(element.GetChildren()) == 0

    def get_controls_handles(self, optimized: bool = False):
        handles = set()

        # For even more faster results (still under development)
        def callback(hwnd, _):
            try:
                # Validate handle before checking properties
                # 先用廉价的 Win32 判断筛掉本服务自己的提示窗口、被 DWM 隐藏的和零尺寸的窗口，
                # 后面的 get_windows 和控件树就不会再对它们做 UIA 调用（见 window_filter）
                if (
                    win32gui.IsWindow(hwnd)
                    and win32gui.IsWindowVisible(hwnd)
                    and not should_skip_window(hwnd)
                    and is_window_on_current_desktop(hwnd)
                ):
                    handles.add(hwnd)
            except Exception:
                # Skip invalid handles without logging (common during window enumeration)
                pass

        win32gui.EnumWindows(callback, None)

        if desktop_hwnd := win32gui.FindWindow("Progman", None):
            handles.add(desktop_hwnd)
        if taskbar_hwnd := win32gui.FindWindow("Shell_TrayWnd", None):
            handles.add(taskbar_hwnd)
        if secondary_taskbar_hwnd := win32gui.FindWindow("Shell_SecondaryTrayWnd", None):
            handles.add(secondary_taskbar_hwnd)
        return handles

    # Tuned retry envelope for transient UIA empty results. The OS
    # briefly returns NULL from GetForegroundWindow during focus
    # transitions, app launches, and notification overlays — three
    # attempts at 100 ms each covers the typical race without
    # noticeably slowing the snapshot path when state is steady.
    _UIA_RETRIES = 3
    _UIA_RETRY_SLEEP_MS = 100

    def get_active_window(self, windows: list[Window] | None = None) -> Window | None:
        """Return the foreground app window, retrying briefly on transient
        empty results.

        GetForegroundWindow can return NULL during focus transitions, app
        launches, and notification-overlay flicker — even when there is a
        visible focused window on screen. Without a retry, Snapshot
        reports "No active window found" and the caller is left blind.
        """
        last_error = None
        for attempt in range(self._UIA_RETRIES):
            try:
                if windows is None:
                    windows, _ = self.get_windows()
                active_window = self.get_foreground_window()
                if active_window is None:
                    # NULL foreground — retry, this often clears on the
                    # next pass once whatever was transitioning settles.
                    sleep(self._UIA_RETRY_SLEEP_MS / 1000.0)
                    continue
                if active_window.ClassName == "Progman":
                    return None
                active_window_handle = active_window.NativeWindowHandle
                for window in windows:
                    if window.handle != active_window_handle:
                        continue
                    return window
                # In case active window is not present in the windows list
                return Window(
                    **{
                        "name": active_window.Name,
                        "is_browser": self.is_window_browser(active_window),
                        "depth": 0,
                        "bounding_box": BoundingBox(
                            left=active_window.BoundingRectangle.left,
                            top=active_window.BoundingRectangle.top,
                            right=active_window.BoundingRectangle.right,
                            bottom=active_window.BoundingRectangle.bottom,
                            width=active_window.BoundingRectangle.width(),
                            height=active_window.BoundingRectangle.height(),
                        ),
                        "status": self.get_window_status(active_window),
                        "handle": active_window_handle,
                        "process_id": active_window.ProcessId,
                    }
                )
            except Exception as ex:
                last_error = ex
                # Same retry policy for transient exceptions —
                # ControlFromHandle(NULL) raises during focus transitions
                # and the next attempt usually succeeds.
                sleep(self._UIA_RETRY_SLEEP_MS / 1000.0)
                continue
        if last_error is not None:
            logger.error(
                f"Error in get_active_window after {self._UIA_RETRIES} retries: {last_error}"
            )
        return None

    def get_foreground_window(self) -> uia.Control | None:
        handle = uia.GetForegroundWindow()
        # NULL handle means no window has foreground focus right now —
        # don't pass that into ControlFromHandle, which would raise.
        if not handle:
            return None
        return self.get_window_from_element_handle(handle)

    def get_window_from_element_handle(self, element_handle: int) -> uia.Control:
        current = uia.ControlFromHandle(element_handle)
        root_handle = uia.GetRootControl().NativeWindowHandle

        while True:
            parent = current.GetParentControl()
            if parent is None or parent.NativeWindowHandle == root_handle:
                return current
            current = parent

    def get_windows(
        self, controls_handles: set[int] | None = None
    ) -> tuple[list[Window], set[int]]:
        try:
            windows = []
            window_handles = set()
            controls_handles = controls_handles or self.get_controls_handles()
            for depth, hwnd in enumerate(controls_handles):
                try:
                    child = uia.ControlFromHandle(hwnd)
                except Exception:
                    continue

                # Filter out Overlays (e.g. NVIDIA, Steam)
                if self.is_overlay_window(child):
                    continue

                if isinstance(child, (uia.WindowControl, uia.PaneControl)):
                    window_pattern = child.GetPattern(uia.PatternId.WindowPattern)
                    if window_pattern is None:
                        continue

                    if window_pattern.CanMinimize and window_pattern.CanMaximize:
                        status = self.get_window_status(child)

                        bounding_rect = child.BoundingRectangle
                        if bounding_rect.isempty() and status != Status.MINIMIZED:
                            continue

                        windows.append(
                            Window(
                                **{
                                    "name": child.Name,
                                    "depth": depth,
                                    "status": status,
                                    "bounding_box": BoundingBox(
                                        left=bounding_rect.left,
                                        top=bounding_rect.top,
                                        right=bounding_rect.right,
                                        bottom=bounding_rect.bottom,
                                        width=bounding_rect.width(),
                                        height=bounding_rect.height(),
                                    ),
                                    "handle": child.NativeWindowHandle,
                                    "process_id": child.ProcessId,
                                    "is_browser": self.is_window_browser(child),
                                }
                            )
                        )
                        window_handles.add(child.NativeWindowHandle)
        except Exception as ex:
            logger.error(f"Error in get_windows: {ex}")
            windows = []
        return windows, window_handles

    def get_screen_size(self) -> Size:
        width, height = uia.GetVirtualScreenSize()
        return Size(width=width, height=height)

    def get_screen_box(self) -> BoundingBox:
        left, top, width, height = uia.GetVirtualScreenRect()
        return BoundingBox(
            left=left,
            top=top,
            right=left + width,
            bottom=top + height,
            width=width,
            height=height,
        )

    @staticmethod
    def parse_display_selection(
        display: int | list[int] | tuple[int, ...] | None,
    ) -> list[int] | None:
        if display is None or display == "":
            return None

        if isinstance(display, bool):
            raise ValueError(
                "display must be a JSON array of zero-based active display indices, for example [0] or [0,1]"
            )

        if isinstance(display, int):
            values = [display]
        elif isinstance(display, (list, tuple)):
            values = list(display)
        else:
            raise ValueError(
                "display must be a JSON array of zero-based active display indices, for example [0] or [0,1]"
            )

        unique_values: list[int] = []
        for value in values:
            if not isinstance(value, int) or value < 0:
                raise ValueError("display must contain only zero-based active display indices")
            if value not in unique_values:
                unique_values.append(value)
        return unique_values or None

    def parse_region_selection(self, region: list[int] | tuple[int, ...] | None) -> uia.Rect | None:
        if region is None or region == "":
            return None

        if not isinstance(region, (list, tuple)) or len(region) != 4:
            raise ValueError("region must be a JSON array of 4 integers [left, top, right, bottom]")

        values = []
        for item in region:
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError("region must contain only integers [left, top, right, bottom]")
            values.append(item)

        left, top, right, bottom = values
        if right <= left or bottom <= top:
            raise ValueError("region must satisfy right > left and bottom > top")

        candidate = uia.Rect(left, top, right, bottom)
        screen_box = self.get_screen_box()
        screen_rect = uia.Rect(screen_box.left, screen_box.top, screen_box.right, screen_box.bottom)
        overlap = candidate.intersect(screen_rect)
        if overlap.width() <= 0 or overlap.height() <= 0:
            raise ValueError(
                f"region {region} does not overlap the virtual screen bounds "
                f"{screen_box.xyxy_to_string()}"
            )

        return candidate

    @staticmethod
    def get_displays() -> list[uia.DisplayInfo]:
        return uia.GetDisplays()

    @staticmethod
    def _display_to_view(display: uia.DisplayInfo) -> Display:
        return Display(
            index=display.index,
            device_name=display.device_name,
            bounding_box=Desktop._rect_to_bounding_box(display.rect),
            primary=display.primary,
        )

    def get_display_union_rect(
        self,
        display_indices: list[int],
        displays: list[uia.DisplayInfo] | None = None,
    ) -> uia.Rect:
        displays = displays if displays is not None else self.get_displays()
        if not displays:
            logger.warning(
                "Monitor enumeration returned no monitors while display filter was requested"
            )
            raise ValueError("No displays detected")

        display_by_index = {display.index: display for display in displays}
        invalid_indices = [index for index in display_indices if index not in display_by_index]
        if invalid_indices:
            available_indices = ",".join(str(display.index) for display in displays)
            logger.warning(
                "Invalid display selection %s. Available displays: %s",
                invalid_indices,
                available_indices,
            )
            raise ValueError(
                f"Invalid display index {invalid_indices[0]}. Available displays: {available_indices}"
            )

        selected_rects = [display_by_index[index].rect for index in display_indices]
        return uia.Rect(
            left=min(rect.left for rect in selected_rects),
            top=min(rect.top for rect in selected_rects),
            right=max(rect.right for rect in selected_rects),
            bottom=max(rect.bottom for rect in selected_rects),
        )

    def get_screenshot(
        self, capture_rect: uia.Rect | None = None, flash: bool = True
    ) -> Image.Image:
        # flash=False 时截完不画橙红闪光框（工具内部连续取证截图用，少闪屏、
        # 也免得闪光框还没消失就被下一次截图拍进去）
        # The persistent AI indicator is hidden and acknowledged before any
        # screenshot backend reads pixels. Physical input is released first so
        # a stalled capture cannot leave the user blocked by an invisible AI.
        controller = get_controller()
        capture_generation = controller.pause_for_capture()
        restored = False
        try:
            with control_overlay.suspend_for_capture():
                if not flash_overlay.cancel_active_flash():
                    raise RuntimeError("Previous screenshot flash did not close before capture")
                image, used_backend = screenshot_capture.capture(capture_rect)
                self._last_screenshot_backend = used_backend
            restored = True
        finally:
            controller.resume_after_capture(capture_generation, restored=restored)
        if flash:
            flash_overlay.show_capture_flash(capture_rect)
        return image

    def get_annotated_screenshot(
        self,
        nodes: list[TreeElementNode],
        cursor_pos: tuple[int, int] | None = None,
        grid_lines: tuple[int, int] | None = None,
        capture_rect: uia.Rect | None = None,
    ) -> Image.Image:
        screenshot = self.get_screenshot(capture_rect=capture_rect)
        annotated_screenshot = screenshot.copy()
        draw = ImageDraw.Draw(annotated_screenshot)
        image_width, image_height = annotated_screenshot.size
        font_size = 12
        try:
            font = ImageFont.truetype("arial.ttf", font_size)
        except IOError:
            font = ImageFont.load_default()

        def get_random_color():
            return "#{:06x}".format(random.randint(0, 0xFFFFFF))

        def clamp(value: float, minimum: float, maximum: float) -> float:
            return max(minimum, min(value, maximum))

        def get_label_size(text: str) -> tuple[int, int]:
            text_box = draw.textbbox((0, 0), text, font=font)
            return text_box[2] - text_box[0] + 4, text_box[3] - text_box[1] + 4

        def draw_label(text: str, x: float, y: float, color: str) -> None:
            label_width, label_height = get_label_size(text)
            label_x = int(clamp(x, 0, max(0, image_width - label_width)))
            label_y = int(clamp(y, 0, max(0, image_height - label_height)))
            draw.rectangle(
                [(label_x, label_y), (label_x + label_width, label_y + label_height)],
                fill=color,
            )
            draw.text((label_x + 2, label_y + 2), text, fill=(255, 255, 255), font=font)

        if capture_rect:
            left_offset, top_offset = capture_rect.left, capture_rect.top
        else:
            left_offset, top_offset, _, _ = uia.GetVirtualScreenRect()

        # Draw grid lines if requested
        if grid_lines:
            w_count, h_count = grid_lines
            for i in range(1, w_count):
                x = image_width * i // w_count
                draw.line([(x, 0), (x, image_height)], fill=(200, 200, 200, 128), width=1)
            for i in range(1, h_count):
                y = image_height * i // h_count
                draw.line([(0, y), (image_width, y)], fill=(200, 200, 200, 128), width=1)

        def draw_annotation(label, node: TreeElementNode):
            box = node.bounding_box
            color = get_random_color()

            adjusted_left = int(box.left - left_offset)
            adjusted_top = int(box.top - top_offset)
            adjusted_right = int(box.right - left_offset)
            adjusted_bottom = int(box.bottom - top_offset)
            clipped_box = (
                int(clamp(adjusted_left, 0, image_width - 1)),
                int(clamp(adjusted_top, 0, image_height - 1)),
                int(clamp(adjusted_right, 0, image_width - 1)),
                int(clamp(adjusted_bottom, 0, image_height - 1)),
            )
            left, top, right, bottom = clipped_box
            if right <= left or bottom <= top:
                return

            draw.rectangle(clipped_box, outline=color, width=2)

            label_text = str(label)
            label_width, label_height = get_label_size(label_text)
            label_x = right - label_width
            label_y = top - label_height - 2
            if label_y < 0:
                label_y = bottom + 2
            draw_label(label_text, label_x, label_y, color)

        # Draw annotations sequentially: PIL ImageDraw is not thread-safe and
        # drawing is GIL-bound, so parallel execution adds risk without speed.
        for i, node in enumerate(nodes):
            draw_annotation(i, node)

        # Draw cursor highlight if pos provided
        if cursor_pos:
            cx, cy = cursor_pos
            acx = int(cx - left_offset)
            acy = int(cy - top_offset)

            # Draw a distinctive marker (e.g., a circle or crosshair with a box)
            r = 15
            draw.ellipse([acx - r, acy - r, acx + r, acy + r], outline="red", width=3)
            draw.line([acx - r, acy, acx + r, acy], fill="red", width=2)
            draw.line([acx, acy - r, acx, acy + r], fill="red", width=2)

            # Draw "Cursor" label
            c_label = "CURSOR"
            draw_label(c_label, acx + r, acy - r, "red")

        return annotated_screenshot

    @staticmethod
    def _rect_to_bounding_box(rect: uia.Rect | None) -> BoundingBox | None:
        if rect is None:
            return None
        return BoundingBox(
            left=rect.left,
            top=rect.top,
            right=rect.right,
            bottom=rect.bottom,
            width=rect.width(),
            height=rect.height(),
        )

    @staticmethod
    def _point_in_region(point: tuple[int, int], region: BoundingBox) -> bool:
        x, y = point
        return region.left <= x < region.right and region.top <= y < region.bottom

    @staticmethod
    def _clip_bounding_box_to_region(
        box: BoundingBox | None, region: BoundingBox
    ) -> BoundingBox | None:
        if box is None:
            return None
        left = max(box.left, region.left)
        top = max(box.top, region.top)
        right = min(box.right, region.right)
        bottom = min(box.bottom, region.bottom)
        if right <= left or bottom <= top:
            return None
        return BoundingBox(
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            width=right - left,
            height=bottom - top,
        )

    def _filter_window_to_region(self, window: Window | None, region: BoundingBox) -> Window | None:
        if window is None:
            return None
        clipped_box = self._clip_bounding_box_to_region(window.bounding_box, region)
        if clipped_box is None:
            return None
        return Window(
            name=window.name,
            is_browser=window.is_browser,
            depth=window.depth,
            status=window.status,
            bounding_box=clipped_box,
            handle=window.handle,
            process_id=window.process_id,
        )

    def _filter_windows_to_region(self, windows: list[Window], region: BoundingBox) -> list[Window]:
        filtered_windows: list[Window] = []
        for window in windows:
            filtered_window = self._filter_window_to_region(window, region)
            if filtered_window is not None:
                filtered_windows.append(filtered_window)
        return filtered_windows

    def _filter_tree_node_to_region(
        self, node: TreeElementNode, region: BoundingBox
    ) -> TreeElementNode | None:
        clipped_box = self._clip_bounding_box_to_region(node.bounding_box, region)
        if clipped_box is None:
            return None
        return TreeElementNode(
            name=node.name,
            control_type=node.control_type,
            window_name=node.window_name,
            bounding_box=clipped_box,
            center=clipped_box.get_center(),
            metadata=node.metadata,
        )

    def _filter_scroll_node_to_region(self, node, region: BoundingBox):
        clipped_box = self._clip_bounding_box_to_region(node.bounding_box, region)
        if clipped_box is None:
            return None
        return node.__class__(
            name=node.name,
            control_type=node.control_type,
            window_name=node.window_name,
            bounding_box=clipped_box,
            center=clipped_box.get_center(),
            metadata=node.metadata,
        )

    def _filter_semantic_node_to_region(
        self,
        node: SemanticNode | None,
        region: BoundingBox,
    ) -> SemanticNode | None:
        if node is None:
            return None

        clipped_box = None
        if node.bounding_box is not None:
            clipped_box = self._clip_bounding_box_to_region(node.bounding_box, region)
            if clipped_box is None:
                return None

        filtered_children = []
        for child in node.children:
            filtered_child = self._filter_semantic_node_to_region(child, region)
            if filtered_child is not None:
                filtered_children.append(filtered_child)

        if node.element_type != "desktop" and clipped_box is None and not filtered_children:
            return None

        filtered_node = SemanticNode(
            control_type=node.control_type,
            element_type=node.element_type,
            name=node.name,
            window_name=node.window_name,
            center=clipped_box.get_center() if clipped_box is not None else node.center,
            bounding_box=clipped_box,
            metadata=dict(node.metadata),
        )
        filtered_node.children = filtered_children
        return filtered_node

    def _filter_tree_state_to_region(self, tree_state, region: BoundingBox):
        filtered_interactive_nodes = []
        for node in tree_state.interactive_nodes:
            filtered_node = self._filter_tree_node_to_region(node, region)
            if filtered_node is not None:
                filtered_interactive_nodes.append(filtered_node)

        filtered_scrollable_nodes = []
        for node in tree_state.scrollable_nodes:
            filtered_node = self._filter_scroll_node_to_region(node, region)
            if filtered_node is not None:
                filtered_scrollable_nodes.append(filtered_node)

        filtered_dom_node = None
        if tree_state.dom_node is not None:
            filtered_dom_node = self._filter_scroll_node_to_region(tree_state.dom_node, region)

        filtered_semantic_root = self._filter_semantic_node_to_region(
            tree_state.semantic_tree_root,
            region,
        )
        if filtered_semantic_root is not None:
            filtered_semantic_root.bounding_box = region
            filtered_semantic_root.center = region.get_center()

        return tree_state.__class__(
            status=tree_state.status,
            root_node=TreeElementNode(
                name="Desktop",
                control_type="PaneControl",
                bounding_box=region,
                center=region.get_center(),
                window_name="Desktop",
                metadata={},
            ),
            dom_node=filtered_dom_node,
            interactive_nodes=filtered_interactive_nodes,
            scrollable_nodes=filtered_scrollable_nodes,
            dom_informative_nodes=tree_state.dom_informative_nodes if filtered_dom_node else [],
            capture_sec=tree_state.capture_sec,
            semantic_tree_root=filtered_semantic_root,
            truncated=tree_state.truncated,
            element_limit=tree_state.element_limit,
        )
