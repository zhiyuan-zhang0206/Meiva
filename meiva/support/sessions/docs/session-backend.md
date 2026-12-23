# PTY session backend

`get_shell_backend(home=...)` in `meiva/support/sessions/backend.py` returns the
`PtySessionBackend` for that home's interactive shells and watchers. The home
determines the PTY service socket and transcript paths. The PTY service owns
the shells, so they survive agent exit and agent-host restart and end when
the service stops or the shell exits.

The backend sends short requests through `meiva/support/sessions/pty/client.py`.
The environment and initial command travel in the body of the request to
the owner-only Unix socket. The service overlays the caller's launch facts
and allowed OS fields on the agent-shell environment. It submits the command
once the login shell is ready. See [PTY sessions](../pty/docs/pty_sessions/pty_sessions.md).

`SessionRecord` carries process identity and launch metadata between the
service and clients. The service's ledger tracks identities for crash
cleanup. The permissions helper owns its separate child table, described in
[Permissions Helper](../../../../meiva_meta_harness/docs/services/agent_runner_side/permissions-helper/permissions-helper.md).

## Allocation and health

`new_session` requires a login shell. It reports service allocation refusal
as false. The interface accepts `exec_cmd` and the interactive shell stays
alive after its command.

`service_available` pings the service. An absent service reports an empty
result on list or presence queries, so callers use ping to decide whether a
failed allocation can be deferred until the service comes up.

## Stop and status

Killing an absent session is a no-op. The service owns graceful-stop timing
and returns the kill mode and whether it interrupted work. A service that
accepts a connection without answering leaves the kill unconfirmed, which
the backend reports as failure and possible interruption. Send and capture
failures identify the operation and session.

A timestamp batch answers every requested name from one listing. Names
absent from that listing map to `None`.
