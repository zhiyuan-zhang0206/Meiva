# Session primitives

MMHR owns persistent PTY lifetimes. The Host and Agent SDK share a PTY transport.
Its component nodes describe the current contracts and implementation.

## Documented components

- [Process Supervision](process-supervision.md) — Process Supervision.
- [Session backend and process supervision](../../../base/daemon/pty/docs/session-backend.md) — Session backend & process supervision.
- [Stopping a process — the kill contract and the non-session trio](stopping.md) — Stopping a process — the kill contract and the non-session trio.
- [PTY session liveness](liveness.md) — PTY session liveness.
- [PTY sessions — every agent interactive shell lives in the pty-sessions service](pty_sessions/pty_sessions.md) — PTY sessions — every agent interactive shell lives in the pty-sessions service.
- [PTY session kill — bounded best-effort closure](session-kill.md) — PTY session kill — bounded best-effort closure.
