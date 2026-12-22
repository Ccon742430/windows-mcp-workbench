"""回归测试：Batch 工具、动作后的现状汇报（after_state）、Snapshot 瘦身。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult

from windows_mcp.desktop import after_state
from windows_mcp.desktop.control import ControlBlocked, current_token
from windows_mcp.tools import batch
from windows_mcp.tools.batch import MAX_STEPS, STEP_TOOLS, parse_steps
from windows_mcp.tools.control_notifications import ControlNotifier, ControlToolGate
from windows_mcp.tree.service import Tree
from windows_mcp.tree.views import SemanticNode, TreeState
from windows_mcp.tree.words import WordBoxes


# ---------------------------------------------------------------- 步骤解析
def test_parse_accepts_flat_and_args_forms_and_ignores_case():
    parsed = parse_steps(
        [
            {"tool": "shortcut", "shortcut": "ctrl+s"},
            {"tool": "Element", "args": {"action": "click", "name": "保存"}},
        ]
    )
    assert parsed == [
        ("Shortcut", {"shortcut": "ctrl+s"}),
        ("Element", {"action": "click", "name": "保存"}),
    ]


def test_parse_accepts_json_string():
    assert parse_steps('[{"tool": "Wait", "duration": 1}]') == [("Wait", {"duration": 1})]


@pytest.mark.parametrize(
    "steps, message",
    [
        ([], "non-empty"),
        ("not json", "JSON list"),
        ([{"shortcut": "ctrl+s"}], 'needs "tool"'),
        ([{"tool": "PowerShell", "command": "dir"}], "cannot run inside Batch"),
        ([{"tool": "Snapshot"}], "cannot run inside Batch"),
        ([{"tool": "Notification", "message": "x"}], "cannot run inside Batch"),
        ([{"tool": "App", "mode": "launch_executable", "executable": "a.exe"}], "launch_executable"),
        ([{"tool": "Wait", "duration": 11}], "limited to 10"),
        ([{"tool": "Wait", "duration": "30"}], "limited to 10"),
        ([{"tool": "WaitFor", "condition": "text", "text": "x", "timeout": 31}], "limited to 30"),
        ([{"tool": "Element", "args": {"action": "click"}, "name": "x"}], "extra keys"),
        ([{"tool": "Element", "args": [1]}], '"args" must be an object'),
        (["Shortcut"], "must be an object"),
    ],
)
def test_parse_rejects_bad_steps(steps, message):
    with pytest.raises(ValueError, match=message):
        parse_steps(steps)


def test_parse_rejects_too_many_steps():
    with pytest.raises(ValueError, match=str(MAX_STEPS)):
        parse_steps([{"tool": "Wait", "duration": 0}] * (MAX_STEPS + 1))


def test_element_ref_list_counts_targets_and_forces_strict_identity():
    assert parse_steps([{"tool": "Element", "refs": ["e2", "e3"], "action": "invoke"}]) == [
        ("Element", {"action": "invoke", "ref": "e2", "strict_ref": True}),
        ("Element", {"action": "invoke", "ref": "e3", "strict_ref": True}),
    ]
    with pytest.raises(ValueError, match="duplicate"):
        parse_steps([{"tool": "Element", "refs": ["e2", "E2"], "action": "invoke"}])
    with pytest.raises(ValueError, match="after expanding"):
        parse_steps(
            [{"tool": "Element", "refs": [f"e{i + 1}" for i in range(MAX_STEPS)], "action": "invoke"},
             {"tool": "Wait", "duration": 0}]
        )


def test_step_tools_exclude_tools_that_bypass_client_approval():
    # 客户端按工具名逐次审批，这些工具绝不能借 Batch 执行
    assert set(STEP_TOOLS).isdisjoint(
        {"PowerShell", "FileSystem", "Registry", "Process", "Scrape", "Clipboard", "Notification", "Batch"}
    )


# ---------------------------------------------------------------- 执行
class FakeController:
    """与门控测试同款的假控制器，外加 checkpoint_current（Batch 每步开始前调用）。"""

    def __init__(self):
        # 上游门控新读的两个属性（控制是否启用、门控策略）
        self.enabled = True
        self.policy = "relaxed"
        self.state = "ready"
        self.calls = []
        self.preempt_after = None  # 第几次 checkpoint_current 之后报告用户已接管

    def status(self):
        return {"state": self.state, "generation": 1, "wait_seconds": 0.0}

    def subscribe(self, callback):
        pass

    def begin_call(self, name):
        if self.state not in ("ready", "ai"):
            raise ControlBlocked("USER_CONTROL", self.status())
        self.calls.append(("begin", name))
        self.state = "ai"
        return 7

    def end_call(self, token):
        self.calls.append(("end", token))

    def checkpoint(self, token):
        if self.state != "ai":
            raise ControlBlocked("CONTROL_PREEMPTED", self.status())

    def checkpoint_current(self):
        self.calls.append(("checkpoint", current_token.get()))
        checks = sum(1 for call in self.calls if call[0] == "checkpoint")
        if self.preempt_after is not None and checks > self.preempt_after:
            self.state = "user"
            raise ControlBlocked("CONTROL_PREEMPTED", self.status())


@pytest.fixture
def server(monkeypatch):
    controller = FakeController()
    monkeypatch.setattr("windows_mcp.desktop.control.get_controller", lambda: controller)
    monkeypatch.setattr(after_state, "capture", lambda: after_state.Before())
    monkeypatch.setattr(after_state, "describe", lambda before, settle=0.3: "Now: test state.")
    mcp = FastMCP("test")
    mcp.add_middleware(ControlToolGate(controller, ControlNotifier(controller)))
    ran = []

    @mcp.tool(name="Shortcut")
    def shortcut(shortcut: str) -> str:
        ran.append(("Shortcut", shortcut, current_token.get(), after_state.is_quiet()))
        return f"Pressed {shortcut}."

    @mcp.tool(name="Click")
    def click(loc: list[int]) -> str:
        ran.append(("Click", tuple(loc), current_token.get(), after_state.is_quiet()))
        if loc == [0, 0]:
            raise ValueError("nothing to click there")
        return f"Clicked at ({loc[0]},{loc[1]})."

    @mcp.tool(name="Type")
    def type_(text: str) -> str:
        ran.append(("Type", text, current_token.get(), after_state.is_quiet()))
        if text == "takeover":
            raise ControlBlocked("CONTROL_PREEMPTED", {"state": "user"})
        return f"Typed {text}."

    @mcp.tool(name="Element")
    def element(action: str, ref: str, strict_ref: bool = False) -> str:
        ran.append(("Element", ref, current_token.get(), after_state.is_quiet()))
        assert strict_ref
        return f"{action} {ref}."

    @mcp.tool(name="Find")
    def find(compact: bool = False) -> ToolResult:
        ran.append(("Find", "", current_token.get(), after_state.is_quiet()))
        if compact:
            return ToolResult(structured_content={"items": [{"ref": "e4", "name": "x" * 2000}]})
        return ToolResult(content="verified")

    batch.register(mcp, get_desktop=lambda: None, get_analytics=lambda: None)
    return SimpleNamespace(mcp=mcp, controller=controller, ran=ran)


@pytest.mark.asyncio
async def test_batch_runs_all_steps_under_one_gate_lease(server):
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "Batch",
            {"steps": [{"tool": "Shortcut", "shortcut": "ctrl+s"}, {"tool": "Click", "loc": [5, 6]}]},
        )
    text = result.content[0].text
    assert text.startswith("Batch: all 2 steps done")
    assert "1. Shortcut: Pressed ctrl+s." in text
    assert "2. Click: Clicked at (5,6)." in text
    assert text.endswith("Now: test state.")
    # 门控只为 Batch 开一次租期，两步都带着同一个控制令牌、都处于 quiet 状态
    assert [c for c in server.controller.calls if c[0] in ("begin", "end")] == [("begin", "Batch"), ("end", 7)]
    assert [(name, token, quiet) for name, _, token, quiet in server.ran] == [
        ("Shortcut", 7, True),
        ("Click", 7, True),
    ]


@pytest.mark.asyncio
async def test_batch_stops_at_first_failure_and_reports_progress(server):
    steps = [
        {"tool": "Shortcut", "shortcut": "ctrl+a"},
        {"tool": "Click", "loc": [0, 0]},
        {"tool": "Shortcut", "shortcut": "ctrl+c"},
    ]
    async with Client(server.mcp) as client:
        with pytest.raises(ToolError) as info:
            await client.call_tool("Batch", {"steps": steps})
    message = str(info.value)
    assert "stopped at step 2 of 3 (Click)" in message
    assert "nothing to click there" in message
    assert "Error calling tool" not in message  # FastMCP 的前缀已去掉
    assert "Not run: 3 Shortcut." in message
    assert "1. Shortcut: Pressed ctrl+a." in message
    assert "Now: test state." in message
    assert [entry[:2] for entry in server.ran] == [("Shortcut", "ctrl+a"), ("Click", (0, 0))]


@pytest.mark.asyncio
async def test_batch_recognises_takeover_raised_inside_a_step(server):
    steps = [{"tool": "Type", "text": "takeover"}, {"tool": "Shortcut", "shortcut": "enter"}]
    async with Client(server.mcp) as client:
        with pytest.raises(ToolError) as info:
            await client.call_tool("Batch", {"steps": steps})
    message = str(info.value)
    assert "the user took back the mouse/keyboard (CONTROL_PREEMPTED)" in message
    assert "Do not poll or replay" in message
    assert "Not run: 2 Shortcut." in message
    assert "This step was started" in message
    assert [entry[0] for entry in server.ran] == ["Type"]


@pytest.mark.asyncio
async def test_batch_does_not_start_next_step_after_takeover(server):
    server.controller.preempt_after = 1  # 第二步开始前发现用户已接管
    steps = [{"tool": "Shortcut", "shortcut": "ctrl+a"}, {"tool": "Shortcut", "shortcut": "ctrl+c"}]
    async with Client(server.mcp) as client:
        with pytest.raises(ToolError) as info:
            await client.call_tool("Batch", {"steps": steps})
    assert "stopped at step 2 of 2" in str(info.value)
    assert "took back" in str(info.value)
    assert "This step did not start." in str(info.value)
    assert [entry[1] for entry in server.ran] == ["ctrl+a"]


@pytest.mark.asyncio
async def test_batch_steps_bypass_call_tool_logging(server, monkeypatch):
    # mcp.call_tool 会对每个失败打整段堆栈（logger.exception）；步骤失败是正常结果，不该刷日志
    original = server.mcp.call_tool

    async def guarded(name, *args, **kwargs):
        assert name == "Batch", f"step {name} went through mcp.call_tool"
        return await original(name, *args, **kwargs)

    monkeypatch.setattr(server.mcp, "call_tool", guarded)
    async with Client(server.mcp) as client:
        with pytest.raises(ToolError, match="nothing to click there"):
            await client.call_tool(
                "Batch",
                {"steps": [{"tool": "Shortcut", "shortcut": "a"}, {"tool": "Click", "loc": [0, 0]}]},
            )
    assert [entry[0] for entry in server.ran] == ["Shortcut", "Click"]


@pytest.mark.asyncio
async def test_batch_validation_error_runs_nothing(server):
    async with Client(server.mcp) as client:
        with pytest.raises(ToolError, match="cannot run inside Batch"):
            await client.call_tool(
                "Batch",
                {"steps": [{"tool": "Shortcut", "shortcut": "ctrl+a"}, {"tool": "PowerShell", "command": "x"}]},
            )
    assert server.ran == []


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["Screenshot", "Move"])
async def test_unavailable_tool_stops_entire_batch_before_any_effect(server, monkeypatch, missing):
    monkeypatch.setattr(after_state, "capture", lambda: pytest.fail("不得读取桌面"))
    body = {"steps": [{"tool": "Click", "loc": [1, 2]}]}
    if missing == "Screenshot":
        body["observe"] = "screenshot"
    else:
        body["steps"].append({"tool": "Move", "loc": [3, 4]})
    async with Client(server.mcp) as client:
        with pytest.raises(ToolError, match=f"{missing} is unavailable"):
            await client.call_tool("Batch", body)
    assert server.ran == []


@pytest.mark.asyncio
async def test_batch_observe_none_skips_state(server, monkeypatch):
    monkeypatch.setattr(after_state, "capture", lambda: pytest.fail("不应读取批前窗口状态"))
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "Batch", {"steps": [{"tool": "Shortcut", "shortcut": "a"}], "observe": "none"}
        )
    assert "Now:" not in result.content[0].text


@pytest.mark.asyncio
async def test_batch_multiple_refs_then_one_verification(server):
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "Batch",
            {
                "steps": [{"tool": "Element", "refs": ["e2", "e3"], "action": "invoke"},
                          {"tool": "Find"}],
                "observe": "none",
            },
        )
    assert result.structured_content == {"completed_steps": 3, "total_steps": 3}
    assert [entry[:2] for entry in server.ran] == [("Element", "e2"), ("Element", "e3"), ("Find", "")]
    assert [entry for entry in server.controller.calls if entry[0] == "begin"] == [("begin", "Batch")]


@pytest.mark.asyncio
async def test_batch_keeps_complete_compact_verification_result(server):
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "Batch",
            {"steps": [{"tool": "Find", "compact": True}], "observe": "none"},
        )
    assert result.structured_content["find_results"] == [
        {"step": 1, "result": {"items": [{"ref": "e4", "name": "x" * 2000}]}}
    ]


# ---------------------------------------------------------------- 动作后的现状
def _patch_desktop(monkeypatch, foreground, windows, focus='Edit "File name"'):
    monkeypatch.setattr(after_state, "_foreground", lambda: foreground)
    monkeypatch.setattr(after_state, "_top_windows", lambda: dict(windows))
    monkeypatch.setattr(after_state, "_focus_text", lambda: focus)
    monkeypatch.setattr(after_state, "_process_name", lambda hwnd: "notepad.exe")
    titles = {1: "Untitled - Notepad", 2: "Save as"}
    monkeypatch.setattr(after_state.win32gui, "GetWindowText", lambda hwnd: titles[hwnd])


def test_describe_reports_new_foreground_dialog_and_focus(monkeypatch):
    _patch_desktop(monkeypatch, 2, {1: "Untitled - Notepad", 2: "Save as"})
    before = after_state.Before(foreground=1, windows={1: "Untitled - Notepad"})
    text = after_state.describe(before, settle=0)
    assert text == (
        'Now: foreground "Save as" (notepad.exe) [changed]; focus Edit "File name"; opened "Save as".'
    )


def test_describe_reports_closed_window_without_change_marker(monkeypatch):
    _patch_desktop(monkeypatch, 1, {1: "Untitled - Notepad"}, focus="")
    before = after_state.Before(foreground=1, windows={1: "Untitled - Notepad", 2: "Save as"})
    assert after_state.describe(before, settle=0) == (
        'Now: foreground "Untitled - Notepad" (notepad.exe); closed "Save as".'
    )


def test_quiet_suppresses_capture_and_report():
    with after_state.quiet():
        assert after_state.is_quiet()
        assert after_state.maybe_capture() is None
        assert after_state.with_after("Pressed a.", after_state.Before()) == "Pressed a."
    assert not after_state.is_quiet()


def test_failed_window_enumeration_does_not_report_closed_windows(monkeypatch):
    _patch_desktop(monkeypatch, 1, {}, focus="")
    monkeypatch.setattr(after_state, "_top_windows", lambda: None)
    before = after_state.Before(foreground=1, windows={1: "Untitled - Notepad", 2: "Save as"})
    assert after_state.describe(before, settle=0) == 'Now: foreground "Untitled - Notepad" (notepad.exe).'


def test_with_after_appends_state(monkeypatch):
    monkeypatch.setattr(after_state, "describe", lambda before, settle=0.3: "Now: x.")
    assert after_state.with_after("Clicked.", after_state.Before()) == "Clicked.\nNow: x."
    assert after_state.with_after("Clicked.", None) == "Clicked."


# ---------------------------------------------------------------- Snapshot 瘦身
def test_semantic_tree_drops_empty_windows_and_click_labels():
    root = SemanticNode(control_type="Desktop", element_type="desktop", name="Desktop")
    app = SemanticNode(control_type="Window", element_type="window", name="Notepad")
    app.add_child(
        SemanticNode(
            control_type="Button",
            element_type="interactive",
            name="OK",
            center=SimpleNamespace(to_string=lambda: "(1,2)"),
        )
    )
    app.add_child(
        SemanticNode(
            control_type="Edit",
            element_type="interactive",
            name="Text",
            center=SimpleNamespace(to_string=lambda: "(3,4)"),
        )
    )
    root.add_child(app)
    root.add_child(SemanticNode(control_type="Window", element_type="window", name=""))
    from windows_mcp.tree.views import _prune_structural

    _prune_structural(root)
    text = TreeState(semantic_tree_root=root).semantic_tree_to_string()
    assert 'window ""' not in text
    assert '(1,2) button "OK"' in text and "[action: click]" not in text
    assert '(3,4) edit "Text"  [action: fill]' in text


def test_automation_id_falls_back_when_not_cached():
    from _ctypes import COMError

    from windows_mcp.tree.service import _automation_id

    class NotCached:
        @property
        def CachedAutomationId(self):
            raise COMError(-2147024809, "参数错误。", (None, None, None, 0, None))

        AutomationId = "RootWebArea"

    assert _automation_id(NotCached()) == "RootWebArea"


def test_fully_covered_window_detection(monkeypatch):
    from windows_mcp.desktop import window_filter as wf

    monkeypatch.setattr(wf.win32gui, "IsIconic", lambda h: False)
    monkeypatch.setattr(wf.win32gui, "GetWindowRect", lambda h: (0, 0, 100, 100))
    monkeypatch.setattr(wf.win32gui, "GetAncestor", lambda h, flag: h)
    monkeypatch.setattr(wf.win32gui, "WindowFromPoint", lambda point: 999)  # 处处都是别的窗口
    assert wf.is_fully_covered(5) is True
    monkeypatch.setattr(wf.win32gui, "WindowFromPoint", lambda point: 5 if point == (85, 85) else 999)
    assert wf.is_fully_covered(5) is False  # 露出一角就照常遍历


def test_long_values_are_clipped_in_snapshot_rows():
    from windows_mcp.tree.views import VALUE_DISPLAY_LIMIT, _node_meta_str

    long_url = "data:text/html," + "x" * 5000
    meta = _node_meta_str({"value": long_url})
    assert len(meta) < VALUE_DISPLAY_LIMIT + 100
    assert "Element get_value reads more" in meta
    assert _node_meta_str({"value": 0.0}) == '  [value:"0.0"]'  # 数字原样显示


def test_zero_word_quota_note_gives_text_once():
    tree = SimpleNamespace(max_word_boxes=0)
    note = Tree._word_truncation_note(tree, WordBoxes(rest_text="hello world"), None)
    assert note.endswith(":] hello world")
    assert "words=true" in note
    # value 里已经有这段文字时不重复
    assert Tree._word_truncation_note(tree, WordBoxes(rest_text="hello world"), "hello world!") is None
    # 只有开头 60 字相同不算重复
    prefix = "A" * 60
    note = Tree._word_truncation_note(tree, WordBoxes(rest_text=prefix + " SECRET_SUFFIX"), prefix)
    assert note is not None and note.endswith("SECRET_SUFFIX")


@pytest.mark.parametrize(
    "steps, expected",
    [
        ([("Wait", {"duration": 0})], 0),
        ([("App", {"mode": "switch"}), ("Type", {"text": "你好"})], 0),
        ([("Type", {"text": "你好", "press_enter": True})], 0.3),
        ([("Type", {"text": "下一行\n"})], 0.3),
        ([("Shortcut", {"shortcut": "ctrl+s"}), ("Find", {})], 0.3),
        ([("Click", {"loc": [20, 20]}), ("Wait", {"duration": 0})], 0.3),
    ],
)
def test_observe_only_waits_for_possible_window_changes(steps, expected):
    assert batch._observation_delay(steps) == expected
