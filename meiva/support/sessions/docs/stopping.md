# Stopping a process

## What it is

The primitives for ending a process Meiva started. Persistent shell sessions are closed
with bounded known-group signaling; job leftovers are diagnostic, while surviving shells
fail closure ([session kill](../pty/docs/session-kill.md);
docs/decisions/runtime/processes/sessions/2026-10-07-pty-best-effort-closure.md). Non-session
processes use `base/host/proc.py` primitives.

## Core responsibilities

### Kill contract

`kill_session(name, graceful=...)` → `(ok, mode)` with mode in `{graceful, forced, noop}`. `mode` reports what **happened**, not what was requested. Idempotent: an absent/dead session is a `noop`. `ok` means **the session is confirmed gone**, not "the kill command was accepted". The PTY service owns graceful-stop timing.

PTY success confirms the known shell session closed; it never certifies every
background or detached process disappeared. Known survivors are diagnostics.

Signal delivery follows the verified launch shape. POSIX launchers exec into
the daemon, so SIGTERM reaches the recorded PID directly.
`base/daemon/shutdown.py` maps the service stop signal to the daemon's
KeyboardInterrupt cleanup. See [session backend](session-backend.md).

### Stops that do not go through a session

Not every process Meiva stops is a named session. Those go through `base/host/proc.py`'s trio — `process_alive` (probe) / `request_stop` (ask) / `force_kill` (force). A pid this user may not signal is handled the same way on all three legs: alive, undeliverable, reported as a survivor — never an exception out of the middle of a stop. Same file: `kill_process_tree` (parent + descendants, enumerated before the kill) and `run_bounded` (a timeout that bounds the work, not just the wrapper).

## Entry points

- `meiva/support/sessions/protocol.py:SessionBackend.kill_session` — the session stop, per backend
- `base/host/proc.py:process_alive` / `request_stop` / `force_kill` — the non-session trio
- `base/host/proc.py:kill_process_tree` / `run_bounded` — tree teardown and a bounded run

## Notes

- The trio keeps liveness, graceful delivery, and force-kill behavior consistent
  across the stop paths that use them.
