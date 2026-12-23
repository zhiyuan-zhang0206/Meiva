# PTY closure

## Closure

`close_all` runs `closure.py` inside the service. It closes known shell sessions
with bounded signaling to known shell/foreground groups. Shell birth
identity is retained. Signal failures raise and surviving shells fail closure;
known job leftovers are reported without themselves failing closure.
New allocations are refused during closure. No all-descendant disappearance
proof is made. See [session kill](../session-kill.md).

Native tests wait for the intended job's own readiness before signaling when
its signal dispositions matter. A transient login-shell child does not prove
that the intended job is ready.

## Service crash

A crash or kill of the service closes the masters and can leave a shell or job
running. Nothing records or sweeps them; end them by hand. Decision:
[PTY best-effort closure](../../../../../../docs/decisions/runtime/processes/sessions/2026-10-07-pty-best-effort-closure.md).

Explicit user stops make one best-effort notification attempt for known closed
busy shells. Those writes retain same-key dedup and never wake a terminated owner.

## Dependencies

- [PTY sessions](pty_sessions.md) — the service and its lifecycle.
- [session kill](../session-kill.md) — the bounded closure guarantee.
