# Developing Workbench

Use a separate Windows Python 3.14 environment. In the repository root run:

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install ".[dev,vision]"
.\.venv\Scripts\python.exe -m pytest -q
```

The test suite uses synthetic frames and mocks at the operating system boundary. Keep these tests independent of real desktop input, browser accounts, network services and a running MCP server. Tool registration tests use an in-memory client. For a focused check:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_workbench.py tests/test_local_control_status.py tests/test_input_sequence.py tests/test_visual_loop.py
```

Include a reproducer and a regression test. If a change affects a multi-step action, cover interruption, focus changes, partial completion and cleanup. Document whether a change came from upstream or was developed here. Preserve license notices. Do not submit machine-specific paths, secrets, application state or real desktop captures.
