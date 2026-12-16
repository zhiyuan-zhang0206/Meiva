# meiva.shell — Facade and Implementation

## Responsibility

The agent-visible entries of [meiva.shell](shell.md) are thin facades.
Each reads what it needs from the process once (the agent host connection, the
workspace, the machine facts a new session starts from) and hands those values to an implementation. The public
signatures are the SDK's contract and do not change for a test's sake; the
implementations take every dependency as an argument, so a test calls them with values
and a real resource.

## Modules

- `meiva/shell/sessions.py:HostShellSessions` — one agent's sessions as the agent host
  allocates them over the Node host SDK socket; the host keeps each session's id, label
  and deadline in its own store. `host_sessions()` is the facade root (it refuses a
  process without an agent host connection), and `session_host` builds the machine facts
  a session forwards from the process environment and this checkout.
- `meiva/shell/session_plan.py` (strict) — what a session may be called and live for
  (`validate_name`, `validate_ttl`) and how session ids map onto the names the backend
  lists (`match_session`, `session_table`).
- `meiva/shell/session_env.py` (strict) — the environment a new session starts with:
  `SessionHost` is the checkout and the forwarded environment a root read once;
  `session_environment` drops `VIRTUAL_ENV` for a session outside the checkout, names the
  owner and applies a watcher's overrides.
- `meiva/shell/background.py:start_host` — runs a background command in a session the
  agent host allocates; the host delivers the completion notice. A run that fails after
  its session exists removes the launch file and kills the session, whatever step failed.
- `meiva/shell/background_plan.py` (strict) — the single line a background session runs
  (`notified_line`), the launch file that carries it and the notify policy (`NotifyPolicy`:
  `notify_policy` turns the caller's text into a member or refuses it with a `ValueError`,
  and `notified_line` takes only members).
- `meiva/shell/log_ring.py` (strict) — where the logs live and which ones the per-workspace
  ring evicts; live-session logs and logs awaiting completion delivery survive the cap.

## Tests

The pure planners (`session_plan`, `session_env`, `background_plan`, `log_ring`,
`completion_plan`) and completion recovery are tested with values in `meiva/shell/tests`.
The host side of a session, its allocation, deadline and completion, is tested with the
agent host in `services/agent_runner/agent_host/invocation/host_runtime/tests`.

## Completion recovery boundary

A completed command and an accepted completion notice are separate outcomes.
The shell preserves the command status even when the gateway is unavailable.
It publishes a `.undelivered` intent beside its output before sending; failed
or uncertain sends leave that intent and log available for operator recovery.
The original send and replay use the same gateway client-message identity,
so acceptance followed by a lost response can be retried without another message.
This applies to shell-level completions, including watchers; it does not replay
a watcher's own application messages or rerun its program.

The operator wires `scripts/host_ops/recover_background_notices.py` into an
existing healthy-gateway check on each participating host. A pass uses explicit
local workspace and installed CLI paths, a host lock, bounded send attempts and
retry spacing; it creates no daemon and performs no remote SSH scans. The
macmini gateway-recovery watcher is the initial integration point. Other hosts
need their own existing authorized recovery entry before automatic replay is
available there. A merged producer alone does not establish fleet recovery.

Malformed receipts remain visible as errors; failed or timed-out sends retain
their intent. Acceptance clears only the intent, leaving the ordinary log ring
to reclaim output later. Pending delivery can therefore exceed the normal log
cap and needs operator attention during a sustained outage. Processes killed
before they publish a completion intent retain the existing no-notice gap.
