# PTY sessions

## What it is

[Liveness](../liveness.md) excludes matching but unreaped zombie PIDs.

Every agent interactive shell and background job runs in the machine's `pty-sessions`
service (`meiva_meta_harness/pty_sessions/`), the launchd sidecar
`meiva.host.<node>.sidecar.pty-sessions` where its plist is installed
(`host_deploy` renders and installs the plist from the unit-spec table and
reloads the unit). It has no database. It holds each session's pty master and an in-memory
session table; `meiva/support/sessions/backend.py:PtySessionBackend` is its client, and the
SDK keeps its named-session surface (`meiva.shell.sessions`, background jobs,
schedules) unchanged. Decision:
[2026-10-03-pty-sessions-service](../../../../../../docs/decisions/runtime/processes/sessions/2026-10-03-pty-sessions-service.md).

Client side, in this package:

- `client.py` — one short unix-socket connection per request, so a restarted
  agent simply dials again. Queries (`has_session`, `list_sessions`)
  read a service that is not listening as "no sessions"
  (`ServiceDownError`); mutating requests raise, after a bounded wait for a
  service still coming up. `kill` of a session with no service is a noop.
  A service that runs but takes no connection (its backlog is full) is not
  absent: every request waits up to its timeout, then raises
  `ServiceUnavailableError`. A request over the 1 MiB that the service reads is
  refused before dialing.
- `protocol.py` — the wire: one JSON object per line, `{id, method, ...}` in,
  `{id, ok, code, data, error}` out, the `id` echoed so the shared ownership
  probe pairs a ping with its answer. Codes: 0 ok, 1 error, 2 bad request, 3 no
  such session.
- `keys.py` — the send-keys vocabulary, translated to bytes before dialing.
- `paths.py` — the socket (`run/pty-sessions.sock`, or a fixed
  `/tmp/meiva-pty-<uid>/<digest>.sock` when the home is too long for `sun_path`),
  the instance lock and the transcript locations.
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
- `screen.py` — the pyte wrapper: incremental UTF-8 decode,
  screen-parity capture rendering.

Service side, in `meiva_meta_harness/pty_sessions/`: `service.py` (the session table, the
request handlers, the event loop), `session.py` (one session: the `pty.fork()`
login shell, its screen, ring and transcript, its kill), and `daemon.py` (the
entry point and instance lock).

The process lifecycle table supplies the PTY sidecar file descriptor limit
and the shell stop plans. Service shutdown sends hangup to shells and
termination to known jobs, then shares a 2 s grace wait and a 3 s kill wait
across the batch.

## Requests

`ping`, `has`, `list` (every live session with pid, birth identity, cwd,
start time), `new`, `send`, `capture`, `resize`, `kill` and `close_all`.
`new` carries the cwd, the
caller's env and the optional
initial command in the request body of a 0600 socket (values never reach an
argv). The service's event loop reads every master and does only I/O;
every request that can block (a fork, a bounded kill, a
capture render) runs on the executor, and `ping` is answered on the loop so the
ownership probe, which times out at three seconds, never queues behind them.

The native concurrency regression forks forty new shells from eight callers
while twenty sessions stream output, five through live screen models. Each new
shell must execute a command and produce its own output under the same load;
those independent checks also use eight callers, and a failed check fails the test.

The service builds a shell environment from the `AGENT_SHELL` process recipe.
Its own `SIDECAR` recipe supplies OS mechanics, homes, and the host's proxy
settings. The `new` request may supply launch facts and allowed OS fields.
Undeclared keys or invalid values fail with `BAD_REQUEST` before a shell forks.

## Session lifetime

A session ends with its shell, a `kill`, `close_all`, or a service stop. A
client restart (an agent or an agent host) does not end it; a
crash or reboot does.
Creation, death, kill and signals are in
[session lifetime](session-lifetime.md).

## Closure

`close_all` runs the one closure inside the service, described in
[closure](closure.md). Known job leftovers are diagnostic; new allocations
are refused meanwhile.

## Namespace

- `$MEIVA_HOME/run/pty-sessions.sock` — the socket (0600).
- `$MEIVA_HOME/run/pty-sessions.lock` — held while a service runs.
- `$MEIVA_HOME/run/pty-close-notices.json` — legacy crash notices; nothing reads them
- `$MEIVA_HOME/logs/<name>.out.log` — the session's byte transcript, capped, which
  `meiva logs rotate` copytruncates and `meiva logs retention` prunes (its
  named-PTY rule covers `<name>.out.log`).

The service keeps no durable session state. The agent host's own shell TTL and background-completion
state lives in `$MEIVA_HOME/state/shells.sqlite3` (`agent_shells` and
`agent_shell_counters`, owned by `HostShells`); see
[agent sessions](../../../../../../meiva_harness/agent/docs/sessions.md).

## Consumers

`meiva/support/sessions/backend.py:PtySessionBackend` (`get_shell_backend(home=...)` on POSIX).
Above it: `meiva.shell.sessions` and the
worktree-removal guard (`meiva_meta_harness/operations/toolchain/git/worktree_guard.py`,
read-only: it never creates a home). Every creation path crosses the same
service allocation lock.

## Boundaries

- POSIX-only (`pty.fork`).
- One pty per session counts against the host-wide `kern.tty.ptmx_max`
  ceiling (macOS default 511) — see `base/native_process/os_platform.py`. The
  service raises its soft descriptor limit toward `DAEMON_FD_LIMIT` (10240) at start, as
  the Agent Host does; a refused raise fails the start.
- One process holds every master: a fault in it ends every session instead of
  one; launchd `KeepAlive` restarts the sidecar when the process exits.
- There is no host-wide allocation freeze or per-session generation: `new`
  accepts a live same-name session idempotently and allocates a missing name
  while the service is not closing. A reboot ends every session; the
  ScheduleManager resumes enabled schedules from durable trigger state.

Initial command metadata is opt-in; see [Initial PTY command provenance](initial-command.md).

Tests: [Screen fixture input](screen-tests.md). Inputs: [PTY path and signal inputs](closure-inputs.md).
