# Process supervision

The [process table](../../../../meiva_meta_harness/host/env/docs/registry.md) defines process
environments and lifecycle plans. Launchd owns the host, web and sidecar units
on macOS. Host deployment renders those units from their process specifications
and manages them through `ProcessSupervisor`.

The [PTY service](../pty/docs/pty_sessions/pty_sessions.md) owns interactive
shells and watchers. It keeps a ledger of process identities and sweeps tracked
shells after a service crash. The [PTY backend](session-backend.md) provides
host-local shell operations. The signed permissions helper owns and re-adopts
its own named children through its socket protocol.

Daemon health uses either a single `Liveness` heartbeat or a `LivenessGroup`
with per-loop progress snapshots. Health probes use the daemon's home, name
and pidfile to identify the installed unit's listener.
