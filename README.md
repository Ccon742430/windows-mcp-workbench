# Windows MCP Workbench

An independent Windows-MCP fork for desktop automation. Locate a control in one window, wait for an interrupted session to become idle in one call, or evaluate a small visual rule locally. Start with three observation tools and enable actions explicitly when needed.

[简体中文](README.zh-CN.md) · [Examples](EXAMPLES.md) · [Safety](SECURITY.md) · [Changes from upstream](CHANGES.md)

Built on [CursorTouch/Windows-MCP at a3d8e01](https://github.com/CursorTouch/Windows-MCP/tree/a3d8e0160fd61d8f1002988333fd11c5ad71a639). The Workbench distribution, changes and support are independent of the upstream maintainers.

## Start with a local client

Use Windows 10 or 11, a signed-in desktop and Python 3.14. Use a **fresh virtual environment**. The distribution and CLI are named `windows-mcp-workbench`, but the Python import is still `windows_mcp`. Installing it beside the upstream package in the same environment can overwrite files.

From the extracted source directory in PowerShell:

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\windows-mcp-workbench.exe serve --help
(Resolve-Path .\.venv\Scripts\windows-mcp-workbench.exe).Path
```

Use the path printed by the last line as the command in a trusted local MCP client. This example shows the common JSON format. Replace the example path and use forward slashes or escaped backslashes.

```json
{
  "mcpServers": {
    "windows-workbench": {
      "command": "C:/tools/workbench/.venv/Scripts/windows-mcp-workbench.exe",
      "args": ["serve", "--transport", "stdio", "--tools", "ControlStatus,ListWindows,Find"]
    }
  }
}
```

The client starts the process over standard input and output. Inspect the client's tool list before use. Expect exactly **ControlStatus**, **ListWindows** and **Find**. Try `ListWindows` with `{"tabs": false}` in a test session. By default, ListWindows omits browser tab enumeration and Find returns compact results. Window titles and control names can still contain private information.

## What the fork adds

| Situation | Tool | Behavior |
| --- | --- | --- |
| A user moves the mouse during a task | ControlStatus | An optional bounded wait avoids repeated polling. An idle status does not authorize resuming after takeover. |
| A button moves between runs | Find, Element | Locate by window and accessibility properties. Check the intended target before any action. |
| Several known operations belong together | Batch | Validate a sequence of desktop steps and stop at the first failure. Earlier effects remain. |
| A key must stay down across several frames | InputSequence | Run up to 64 frames with at most five seconds of requested input time. |
| A small on-screen marker changes | VisualLoop | Compare colors, pixel changes or templates in a foreground region. The default mode only observes. |

Use [the observation examples](EXAMPLES.md) before enabling actions. For vision dependencies run `.\.venv\Scripts\python.exe -m pip install ".[vision]"`. See [CONTRIBUTING.md](CONTRIBUTING.md) for offline test cases.

## Configuration and limits

The default config location is `~/.windows-mcp-workbench/config.toml`. Check inherited `WINDOWS_MCP_*` environment variables before use. Tool names are case-sensitive. ControlStatus stays registered. An explicit allowlist is the clearest way to restrict the exposed surface. **Exclusion-only configuration starts from the full tool set**, which can include shell, registry, network and input tools.

The control indicator and foreground checks help coordinate input. They cannot undo a submitted command, guarantee exclusive access, or prevent a client from forwarding tool results. Keep the server local and stop on unexpected focus changes. Read [SECURITY.md](SECURITY.md) before enabling other tools.

## License

See [MIT](LICENSE.md), the [Apache-2.0 text](LICENSE-APACHE-2.0) for the adapted UI Automation code, and [third-party notices](THIRD_PARTY_NOTICES.md).
