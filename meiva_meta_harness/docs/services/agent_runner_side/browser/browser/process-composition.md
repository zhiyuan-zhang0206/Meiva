# Browser MCP process composition

`meiva_meta_harness.desktop.browser.mcp_daemon.main` captures one `LoadedCommit`, boots
the process environment from `--home`, assembles `BrowserMcpEntryWiring`
(machine identity from `--machine-name`, clock from `system_clock(env)`, home,
CDP port and launch facts), and passes the image to `init_gateway_process`.
An unknown image remains unknown rather than borrowing a later checkout's
version.

`run` takes the home, CDP port, connect-timeout reader, clock, default page TTL
and optional socket path. It opens one upstream connection through
`create_upstream`, serves the Unix socket, and runs the upstream watchdog, the
expired-page reaper, tab-group convergence and auto-pin setup per connection.
Upstream stack close on shutdown is bounded (`bounded_stack_close`); the lock-free Unix
`ping`, shared page registry and internal reconnect policy are unchanged. Chrome
and MCP requests use CDP and the Unix socket and need no database.
