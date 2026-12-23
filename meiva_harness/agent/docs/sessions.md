# Agent Sessions

Agent execution belongs to
the Agent Host on each machine; an agent has no main-process session.
Interactive shells and watchers are held by the machine's `pty-sessions`
service and reached through `get_shell_backend(home=...)`. Its socket and ledger are
scoped to the local `MEIVA_HOME`.

## Names and lifetime

`meiva_meta_harness/host/env/names.py:session_name()` assembles `meiva-<service>` names.
A persistent agent shell is `meiva-agent-<id>-shell-<n>[-<name>]`.

Shell handles are monotonic and never reused after closure. A rebuilt shell
receives a new handle; an old capture request cannot address its replacement.
Agent terminate/restart and Host restarts preserve shells.

The host keeps the minimum shell lifecycle state in
`$MEIVA_HOME/state/shells.sqlite3`: `agent_shell_counters` (the monotonic handle
counter) and `agent_shells` (TTL, label and background-completion rows). The
agent host sweeps those rows every two seconds and releases or reaps expired
and orphaned sessions; it is not a recovery journal. The pty-sessions service is
documented in
[PTY sessions](../../../meiva/support/sessions/pty/docs/pty_sessions/pty_sessions.md).

## Identity and environment

The agent host supplies identity through `Runtime[MeivaContext]`. `meiva/support/turn_resources.py` retains original Meiva Harness admission/resource scopes; it does not attribute ordinary logs or select SDK identity.
It does not set process-wide agent identity. Disposable execute children carry
an explicit per-agent request (its `MeivaContext` description); watcher/schedule
children derive their context from `MEIVA_AGENT_ID`. A bare persistent shell has no agent identity.

Persistent shells start from the `AGENT_SHELL` recipe. The PTY service supplies
account and Meiva homes, host proxy settings and OS mechanics. The caller
supplies declared launch facts including the agent identity, SDK sockets and
checkout interpreter. Command arguments and child environments carry no host
credential values.

## Related contracts

- [Agent Lifecycle](lifecycle.md) — agent control
- [Environment Variables](env-vars.md) — environment surface
- [PTY sessions — every agent interactive shell lives in the pty-sessions service](../../../meiva/support/sessions/pty/docs/pty_sessions/pty_sessions.md) — PTY resource owner
