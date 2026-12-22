# Small, observable examples

Each block below is an MCP **argument object**. Select the named tool in a local client. Use a disposable test window with no sensitive information. The first three examples use the allowlist from [the quick start](README.md).

### ListWindows

```json
{"tabs": false}
```

Confirm the title, process and handle for a test window. Leave browser tab listing off unless needed.

### Find

```json
{"window": "notepad.exe", "control_type": "Button", "limit": 5, "compact": true}
```

Use the actual window handle if there is more than one match. Empty results are possible. Confirm the window and the accessibility labels before changing filters. This search does not click a result.

### ControlStatus

```json
{"timeout": 12}
```

Omit the timeout for a snapshot. The optional wait accepts 0–30 seconds. The budget covers the state wait inside the tool. Client startup and transport may add latency. A held key can keep the state at `user` even when the idle countdown reaches zero. Stop if the result is unavailable, blocked or timed out. After deliberate takeover, wait for explicit handback.

### VisualLoop in observation mode

Install the vision extra. Use `--tools ControlStatus,ListWindows,Find,Screenshot,VisualLoop` only if the test window may be captured. This also exposes the Screenshot tool directly. Leave InputSequence disabled during observation.

Replace the rectangle with a small area entirely inside the intended visible foreground window on one monitor. The example looks for a connected green region for at most half a second. The right and bottom edges are excluded.

```json
{
  "mode": "observe",
  "duration_ms": 500,
  "rules": [
    {"name": "marker", "region": [120, 120, 200, 200], "color": "#00FF00"}
  ]
}
```

Look at the reported window handle, matches and timing. No match is a valid observation. Confirm the window again if it moves. Do not turn an unexpected result into a click.

### InputSequence frame semantics

A frame lists the complete held state. A key listed again stays down. Omitting it releases it. A single empty frame such as `{"frames":[{"ms":50}]}` requests a pause. Even an empty sequence enters desktop coordination. For action development start with [mock tests](tests/test_input_sequence.py), bind the exact foreground handle and check the observed result after each run. Never replay a partly executed sequence.
