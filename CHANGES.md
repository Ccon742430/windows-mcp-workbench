# Workbench 0.1.0

This source distribution was extracted from a locally developed branch based on [CursorTouch/Windows-MCP, commit a3d8e0160fd61d8f1002988333fd11c5ad71a639](https://github.com/CursorTouch/Windows-MCP/commit/a3d8e0160fd61d8f1002988333fd11c5ad71a639). The comparison below uses that revision. Later upstream releases may differ.

| Area | Workbench change | Where to inspect |
| --- | --- | --- |
| Coordination | Wait once for an idle-state change, with cancellation and listener cleanup. Preserve status-only queries. | [ControlStatus](src/windows_mcp/tools/control_status.py), [tests](tests/test_local_control_status.py) |
| Window targeting | List open windows, locate single-window controls, and act on references with availability checks. | [Element and Find](src/windows_mcp/tools/element.py), [locator tests](tests/test_element_locator.py) |
| Local execution | Validate ordered desktop steps and stop on the first failure. | [Batch](src/windows_mcp/tools/batch.py), [tests](tests/test_local_batch.py) |
| Timing | Model held inputs as timed frames. Check focus and release pending inputs when exiting. | [InputSequence](src/windows_mcp/tools/input_sequence.py), [tests](tests/test_input_sequence.py) |
| Visual feedback | Sample a small foreground region, evaluate color, template or change rules, and distinguish simulation from input. | [VisualLoop](src/windows_mcp/tools/visual_loop.py), [tests](tests/test_visual_loop.py) |
| Distribution | Separate command, configuration and scheduled-task names. Remove the built-in PostHog client. Restrict the default tool list. | [CLI](src/windows_mcp/__main__.py), [registration tests](tests/test_workbench.py) |

The upstream Windows integration, MCP transport, desktop coordination and UI Automation foundations remain attributed to their authors. See [third-party notices](THIRD_PARTY_NOTICES.md). This package includes a focused offline test suite. Private integrations, local install state, field recordings and live-desktop test harnesses are excluded.
