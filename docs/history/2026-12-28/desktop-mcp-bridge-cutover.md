# Desktop MCP stdio bridge cutover

Release staging now supplies the native bridge. Keeping an interpreter fallback
would hide a missing release artifact and keep two stdio implementations in
service. External harnesses require an executable `meiva-mcp-bridge` when they
mount a desktop service. A missing executable fails during session configuration.
Development callers can provide an executable path in `MEIVA_RUST_MCP_BRIDGE`.

The shared MCP daemon continues to dial the desktop services directly.
Their built-in declarations select that transport, so they carry no child
command. The host's local route client still uses the desktop daemon's socket
protocol. The Rust CI lane drives the executable against a simulated daemon
and checks its replies with the MCP SDK and explicit wire expectations.

[Original decision](../../decisions/runtime/2026-12-25-rust-mcp-bridge-and-cli.md)
