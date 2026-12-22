# Desktop safety and privacy

Use a trusted local client with standard input and output. Start with the explicit allowlist in the [quick start](README.md) and check the advertised tool list. Review client permissions separately. A desktop automation server can operate with the privileges of the account that started it.

- Window titles, accessible control names and ordinary text fields can be sensitive. Keep `tabs=false` for ListWindows and `compact=true` for Find when extra context is unnecessary. A client may forward tool results to a remote model.
- An explicit allowlist takes precedence. Exclusion-only configuration starts from all tools. Keep shell, registry, process, file, clipboard, browser and screenshot capabilities off unless the task needs them. ControlStatus remains available. The desktop control policy governs input coordination, not access to files or network resources.
- Enabling Screenshot allows image capture. VisualLoop requires Screenshot even for observation. A desktop rectangle can contain overlapping content. Confirm the visible foreground window and region. With Scrape enabled, normal HTTP retrieval contacts the requested site. Page text returned by Scrape becomes available to the MCP client and may be sent to its model.
- Control coordination may install input hooks and temporarily suppress physical input during actions. Moving the physical mouse substantially or pressing Ctrl+Alt+Shift+Backspace requests takeover. Allow for latency. On loss of focus, unexpected input or deliberate takeover, stop and inspect progress. Wait for explicit handback. Commands already launched may continue and completed actions cannot be undone by cancellation.
- The built-in PostHog client is removed. Dependency settings and client behavior are separate. Review inherited MCP environment variables before connecting. Do not expose a desktop session to an untrusted network.

Report sensitive problems privately to the maintainer or through a private security advisory if enabled. Include package versions, a minimal synthetic example and the observed result. Do not include credentials, personal window titles, full logs, screenshots or private application data.
