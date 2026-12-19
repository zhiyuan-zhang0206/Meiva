# Computer MCP process composition

`services.desktop.computer.mcp_daemon.main` captures one `LoadedCommit`, boots
the process environment from `--home`, resolves `--machine-name` into launch and
machine facts, builds the clock from `system_clock(env)`, and passes the image
to `init_gateway_process`. Audit state is a local `0600` SQLite store under
`<home>/state/computer-audit.sqlite3`.

`main` passes the resolved home, clock, config, machine facts and the local
helper client (when the platform has one) to
`run(sock, ..., helper=..., clock=..., home=..., config=..., audit_store=...)`,
which hands the clock to `ComputerMcpDaemon` and the loop watchdog and the home
to the daemon, so captures and the compiled OCR helper land under that home's
`logs/computer`. The daemon takes every time from it: the task-session envelope's epoch seconds
(`first_action_at`, `last_action_at`) and the capture stamp that names a screenshot,
`logs/computer/snapshots/agent-<id>-<UTC YYYYmmddTHHMMSSffffff>.png`. That name is the shape
`meiva logs retention` matches, so a capture named any other way is never reclaimed.

`run` keeps the computer-use configuration, single-instance guard and handler
identity; its socket path is a required argument that `main()` builds from the home it read. Its shutdown still stops the loop
watchdog, closes the listener, joins the watchdog within one second, then drains
the tracked clients within the configured bound, and unlinks the socket. Errors keep their existing propagation and the
lock-free Unix `ping` payload remains unchanged.

Stopping requests the watchdog's exit and waits for the actual thread before returning,
including when the serving task is cancelled. Failure to join within one second triggers
the existing process dump-and-exit boundary. Real Unix socket tests cover SIGTERM and cancellation.
