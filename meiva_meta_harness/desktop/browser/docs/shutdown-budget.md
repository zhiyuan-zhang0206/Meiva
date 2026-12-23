# Browser shutdown budget

The [process table](../../../../base/host/env/process_lifecycle.py) gives the
`MCP_CHILD` SDK close request 10 seconds. Browser MCP applies that budget to
the upstream stack and listener cleanup sequentially. The browser keeper
allows the `BROWSER_COMPANION` child 20 seconds after SIGTERM before signalling
that PID with SIGKILL. Launchd's `ExitTimeOut` of 30 seconds bounds the unit.
The MCP SDK owns the upstream's child group and terminates it when the stdio
stack closes. The current POSIX SDK creates its own session, whose lifetime
cannot depend on launchd cleaning up the browser unit's group.

Reviewing a change to the cleanup sequence is semantic; no test counts the
cleanup calls themselves.

## Daemon test premises

`meiva_meta_harness/desktop/browser/tests/test_browser_mcp_daemon_stop.py` runs the real daemon with a fake `npx`
upstream and a listening socket standing in for independently retained Chrome.
A successful `list_tools` round trip establishes the upstream connection before
normal-stop assertions. It does not exercise a real Chrome session.

The private home is under `/tmp` to keep the Unix socket within macOS's 104-byte
path limit. The fake upstream mode is baked into its script because the MCP
stdio environment comes from the [process table](../../../../base/host/env/processes.py).
The daemon command supplies the test CDP port and machine name as explicit flags.
The hung-connect test requires SIGTERM to finish within 15 seconds.

Separate in-process cases inject cancelled sessions and wedged cleanup. They
check remaining cleanup and bounded completion under those injected conditions;
they do not establish that every possible shutdown fault completes successfully.
`CancelledError` is outside `Exception`, so suppressing only `Exception` while
awaiting a cancelled session can skip the remaining cleanup.
