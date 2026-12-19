# PTY sessions

## What it is

[Liveness](../liveness.md) excludes matching but unreaped zombie PIDs.

Every agent interactive shell and background job runs in the machine's `pty-sessions`
service (`services/agent_runner/pty_sessions/`), the launchd sidecar
`io.meiva.host.<node>.sidecar.pty-sessions` where its plist is installed (the plist
is installed outside this repo; `host_deploy` discovers and reloads the installed
unit). It has no database. It holds each session's pty master and an in-memory
session table; `base/sessions/backend.PtySessionBackend` is its client, and the
SDK keeps its named-session surface (`meiva.shell.sessions`, background jobs,
schedules) unchanged. Decision:
[2026-10-03-pty-sessions-service](../../../../../docs/decisions/runtime/processes/sessions/2026-10-03-pty-sessions-service.md).

Client side, in this package:

- `client.py` — one short unix-socket connection per request, so a restarted
  agent simply dials again. Queries (`has_session`, `list_sessions`,
  `live_sessions`) read a service that is not listening as "no sessions"
  (`ServiceDownError`); mutating requests raise, after a bounded wait for a
  service still coming up. `kill` of a session with no service is a noop.
- `protocol.py` — the wire: one JSON object per line, `{id, method, ...}` in,
  `{id, ok, code, data, error}` out, the `id` echoed so the shared ownership
  probe pairs a ping with its answer. Codes: 0 ok, 1 error, 2 bad request, 3 no
  such session.
- `keys.py` — the send-keys vocabulary, translated to bytes before dialing.
- `paths.py` — the socket (`run/pty-sessions.sock`, or a fixed
  `/tmp/meiva-pty-<uid>/<digest>.sock` when the home is too long for `sun_path`),
  the instance lock, the ledger and the transcript locations.
- `socket_dir.py` — the ownership check on the `/tmp` fallback: the service
  creates the directory 0700 (or requires an existing one to be a real 0700
  directory this uid owns) before binding, and every client requires the same of
  the directory and a real socket this uid owns before dialing. A mismatch fails
  with the path, the expected and actual owner/mode/type and the manual fix
  (remove the path, or `chmod 700` a directory that is yours); nothing is
  chmod-ed or rerouted automatically.
- `closure.py` — the one closure, see below.
- `process_groups.py` — bounded known-group signaling, see
  [session kill](../session-kill.md).
- `allocation_freeze.py` — the home's marker and allocation mutex. The marker
  carries one operator-owned generation; only that generation can resume
  allocation. It has no gateway or data-plane dependency.
- `screen.py` — the pyte wrapper: incremental UTF-8 decode, raw ring buffer,
  screen-parity capture rendering.

Service side, in `services/agent_runner/pty_sessions/`: `service.py` (the session table, the
request handlers, the event loop), `session.py` (one session: the `pty.fork()`
login shell, its screen, ring and transcript, its kill), `ledger.py` (the crash
ledger and its sweep), `daemon.py` (the entry point and instance lock),
`shutdown_budget.py` (the stop waits passed to `PtyService.serve`).

The service closes the known session and job identities with one shared grace
wait after hangup/termination, then one shared kill wait for survivors. `daemon.py`
passes `shutdown_budget.SHUTDOWN_HANGUP_WAIT_S` (2 s) and
`shutdown_budget.SHUTDOWN_KILL_S` (3 s) to `PtyService.serve`; the module also
declares `SHUTDOWN_CEILING_S` (20 s), which no current code reads. It does not
measure total shutdown latency.

## Requests

`ping`, `has`, `list` (every live session with pid, birth identity, cwd,
start time and allocation generation), `new`, `send`, `capture`, `resize`,
`kill`, `close_all` and `fence_agent_shells`. `new` carries the cwd, the
caller's env and the optional
initial command in the request body of a 0600 socket (values never reach an
argv, #974). The service's event loop reads every master and does only I/O;
every request that can block (a fork, a bounded kill, a
capture render) runs on the executor, and `ping` is answered on the loop so the
ownership probe, which times out at three seconds, never queues behind them.

`fence_agent_shells` is the terminal-lifecycle acknowledgement for one agent:
it records an exclusive session-index cutoff, closes all currently visible
shells below it, and refuses any delayed old `new` thereafter. Its state lasts
in `$MEIVA_HOME/run/pty-terminal-fences.json`, which the service restores
before accepting allocations. The lifecycle backend persists it before it dials
the service; an unavailable socket is therefore an unknown closure, never a
successful empty acknowledgement. A malformed fence file refuses agent-shell
allocation until an operator repairs the evidence.

A service error propagates after the backend has persisted the local cutoff; a subsequent
daemon generation loads the durable cutoff.

The native concurrency regression forks forty new shells from eight callers
while twenty sessions stream output, five through live screen models. Each new
shell must execute a command and produce its own output under the same load;
those independent checks also use eight callers, and a failed check fails the test.

A shell's base environment is the service's, minus `MEIVA_PROCESS_PROFILE` and
`VIRTUAL_ENV`, overlaid by the caller's forwarded env. A variable that only the
creating process held does not ride into the shell unless it is forwarded.

## Session lifetime

A session ends with its shell, a `kill`, `close_all`, or a service stop. A
client restart (an agent, an agent host or a gateway) does not end it; a
crash or reboot does.
Creation, death, kill, signals and the operator freeze are in
[session lifetime](session-lifetime.md).

## Closure and the ledger

`close_all` runs the one closure inside the service; a ledger lets the
next start sweep what a crashed service left running. Both are described in
[closure and ledger](closure-and-ledger.md). The retired cluster stop turned the
closure's answer into owner notices (`ops/pty_close_notices/`, which no current command
calls) and failed on a surviving shell; known job leftovers are diagnostic; new allocations
are refused meanwhile.
A crash sweep records its result in local logs. It neither sends owner notices
nor stages or replays a batch across restarts. Existing notice files remain
untouched for operator inspection.

## Namespace

- `$MEIVA_HOME/run/pty-sessions.sock` — the socket (0600).
- `$MEIVA_HOME/run/pty-sessions.lock` — held while a service runs.
- `$MEIVA_HOME/run/pty-sessions.json` — the ledger.
- `$MEIVA_HOME/run/pty-close-notices.json` — legacy crash notices, retained for inspection
- `$MEIVA_HOME/logs/<name>.out.log` — the session's byte transcript, capped, which
  `meiva logs rotate` copytruncates and `meiva logs retention` prunes (its
  named-PTY rule covers `<name>.out.log`).
- `$MEIVA_HOME/pty-allocation-freeze.json` and `pty-allocation.lock` — the
  allocation freeze.

## Consumers

`base/sessions/backend.PtySessionBackend` (`get_shell_backend(home=...)` on POSIX).
Above it: `meiva.shell.sessions`, the gateway ScheduleManager, the
`ops.cluster_status`
capture/kill, the worktree-removal guard (`base/toolchain/git/worktree_guard.py`,
read-only: it never creates a home). Every creation path crosses the same
allocation lock.

## Boundaries

- POSIX-only (`pty.fork`).
- One pty per session counts against the host-wide `kern.tty.ptmx_max`
  ceiling (macOS default 511) — see `base/native_process/os_platform.py`. The
  service raises its soft descriptor limit toward `DAEMON_FD_LIMIT` (10240) at start, as
  the Agent Host does; a refused raise fails the start.
- One process holds every master: a fault in it ends every session instead of
  one; launchd `KeepAlive` restarts the sidecar when the process exits.
- [PTY allocation generation boundary](../generation-boundary.md) defines the desired-state implications of
  a freeze and the fail-closed corrupt-marker repair contract.
- A session carries the generation under which it was admitted. A desired-state
  owner may rebuild a missing session only when its persisted desired generation
  is current; superseded exact sessions are reaped instead. A reboot ends every
  session; the ScheduleManager resumes enabled schedules from durable trigger state.

Initial command metadata is opt-in; see [Initial PTY command provenance](initial-command.md).

Tests: [Screen fixture input](screen-tests.md). Inputs: [PTY path and signal inputs](closure-inputs.md).
