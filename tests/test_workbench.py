"""只注册内存中的 MCP 工具，不启动桌面服务。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import tomllib

import click
from click.testing import CliRunner
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
import pytest

import windows_mcp
from windows_mcp import __main__ as cli
from windows_mcp.desktop.control import ControlCoordinator
from windows_mcp.infrastructure.config import CONFIG_DIR
from windows_mcp.tools import app as app_tools, register_all, snapshot
from windows_mcp.tools.control_policy import CLASSIFIED_TOOLS
from windows_mcp.tools.control_notifications import ControlToolGate, gate_options_from_env


def test_cli_matches_source_checkout():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert Path(windows_mcp.__file__).resolve().is_relative_to(root / "src")
    assert project["scripts"] == {"windows-mcp-workbench": "windows_mcp.__main__:main"}
    assert CONFIG_DIR.name == ".windows-mcp-workbench"
    assert cli._TASK_NAME == "windows-mcp-workbench-server"
    help_text = CliRunner().invoke(cli.main, ["serve", "--help"])
    assert help_text.exit_code == 0 and "--tools" in help_text.output


@pytest.mark.parametrize("names", ["", ",  ,"])
def test_empty_tool_allowlist_cannot_start_all_tools(names, monkeypatch):
    monkeypatch.setattr(cli, "install_selfpipe_guard", lambda: None)
    monkeypatch.setattr(cli.asyncio, "set_event_loop_policy", lambda _: None)
    monkeypatch.setattr(cli, "discover_config_path", lambda _: None)
    monkeypatch.setattr(cli, "_run_server", lambda **kwargs: pytest.fail("unexpected startup"))
    result = CliRunner().invoke(cli.main, ["serve", "--tools", names])
    assert result.exit_code != 0 and "--tools needs at least one tool name" in result.output


def test_missing_registry_rejects_tool_filter():
    with pytest.raises(click.ClickException):
        cli._apply_tool_filter(object(), ["Find"], None)


def test_missing_removal_api_refuses_to_serve(monkeypatch):
    app = make_app()
    monkeypatch.setattr(app.local_provider, "remove_tool", None)
    with pytest.raises(click.ClickException, match="Refusing to serve"):
        cli._apply_tool_filter(app, None, None)


def make_app(desktop=None):
    app = FastMCP("test-workbench")
    register_all(app, get_desktop=lambda: desktop, get_analytics=lambda: None)
    return app


@pytest.mark.parametrize(
    "included, excluded, expected",
    [
        (None, None, {"ControlStatus", "ListWindows", "Find"}),
        (["ListWindows", "Find"], None, {"ControlStatus", "ListWindows", "Find"}),
        (["Find"], ["Find"], {"ControlStatus", "Find"}),
        (None, ["Click", "Type"], CLASSIFIED_TOOLS - {"Click", "Type"}),
    ],
)
async def test_filter_allows_exact_tools(included, excluded, expected):
    app = make_app()
    cli._apply_tool_filter(app, included, excluded)
    async with Client(app) as client:
        assert {tool.name for tool in await client.list_tools()} == expected
    # 服务内部按名称查询工具，必须和客户端能看到的列表一致。
    for name in CLASSIFIED_TOOLS:
        assert (await app.get_tool(name) is not None) == (name in expected), name


@pytest.mark.parametrize(
    "included, excluded",
    [(["find"], None), (None, ["Typo"]), (["Find"], ["Typo"]), (None, ["ControlStatus"])],
)
def test_bad_filters_fail_before_serving(included, excluded):
    with pytest.raises(click.ClickException):
        cli._apply_tool_filter(make_app(), included, excluded)


async def test_server_defaults_filter_before_run(monkeypatch):
    app = make_app()
    started = Mock()
    monkeypatch.setattr(app, "run", started)
    monkeypatch.setattr(cli, "_build_mcp", lambda: app)
    cli._run_server("stdio", "localhost", 8000)
    started.assert_called_once()
    async with Client(app) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert set(tools) == {"ControlStatus", "ListWindows", "Find"}
    assert tools["Find"].input_schema["properties"]["compact"]["default"] is True
    assert tools["ListWindows"].input_schema["properties"]["tabs"]["default"] is False


async def test_tab_titles_are_opt_in(monkeypatch):
    window = SimpleNamespace(is_browser=True, handle=4)
    read_tabs = Mock(return_value=["mock tab"])
    monkeypatch.setattr(app_tools.app_windows, "list_app_windows", lambda: [window])
    monkeypatch.setattr(app_tools.app_windows, "browser_tabs", read_tabs)
    monkeypatch.setattr(app_tools.app_windows, "format_windows", lambda _, tabs: str(tabs))
    async with Client(make_app()) as client:
        await client.call_tool("ListWindows")
        read_tabs.assert_not_called()
        await client.call_tool("ListWindows", {"tabs": True})
        read_tabs.assert_called_once_with(4)


@pytest.mark.parametrize("vision", [True, "true", "TRUE"])
async def test_snapshot_blocks_capture_without_screenshot(monkeypatch, vision):
    app = make_app()
    cli._apply_tool_filter(app, ["Snapshot"], None)
    capture = Mock(return_value={})
    monkeypatch.setattr(snapshot, "capture_desktop_state", capture)
    monkeypatch.setattr(snapshot, "build_snapshot_response", lambda *a, **kw: ["state"])
    async with Client(app) as client:
        with pytest.raises(ToolError, match="Screenshot is unavailable"):
            await client.call_tool("Snapshot", {"use_vision": vision})
        capture.assert_not_called()
        await client.call_tool("Snapshot", {"use_vision": False})
    assert capture.call_args.kwargs["use_vision"] is False


async def test_snapshot_can_capture_when_enabled(monkeypatch):
    app = make_app()
    cli._apply_tool_filter(app, ["Snapshot", "Screenshot"], None)
    capture = Mock(return_value={})
    monkeypatch.setattr(snapshot, "capture_desktop_state", capture)
    monkeypatch.setattr(snapshot, "build_snapshot_response", lambda *a, **kw: ["state"])
    async with Client(app) as client:
        await client.call_tool("Snapshot", {"use_vision": True})
    assert capture.call_args.kwargs["use_vision"] is True


async def test_scrape_returns_content_directly():
    app = make_app(SimpleNamespace(scrape=lambda url: "sample page"))
    async with Client(app) as client:
        args = {"url": "https://example.invalid/"}
        response = await client.call_tool("Scrape", args)
        assert "sample page" in response.content[0].text


@pytest.mark.parametrize("dom, sampling", [(False, True), (True, "true"), (False, "TRUE")])
async def test_scrape_rejects_sampling_before_reading(dom, sampling):
    desktop = Mock()
    async with Client(make_app(desktop)) as client:
        args = {"url": "https://example.invalid/", "use_dom": dom, "use_sampling": sampling}
        with pytest.raises(ToolError, match="Client sampling is unavailable"):
            await client.call_tool("Scrape", args)
    desktop.scrape.assert_not_called()
    desktop.get_state.assert_not_called()


@pytest.mark.parametrize("tool", ["Find", "VisualLoop"])
async def test_strict_policy_requires_control_even_for_observation(tool):
    owner = ControlCoordinator()
    owner.policy = "strict"
    owner._state = "unavailable"
    context = SimpleNamespace(message=SimpleNamespace(name=tool, arguments={}))
    gate = ControlToolGate(owner, SimpleNamespace(remember=lambda _: None), **gate_options_from_env({}))
    observe = AsyncMock()
    with pytest.raises(ToolError, match="CONTROL_UNAVAILABLE"):
        await gate.on_call_tool(context, observe)
    observe.assert_not_called()
