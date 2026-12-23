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
  a session takes from the bound launch environment and this checkout.
- `meiva/shell/session_plan.py` (strict) — what a session may be called and live for
  (`validate_name`, `validate_ttl`) and how session ids map onto the names the backend
  lists (`match_session`, `session_table`).
- `meiva/shell/session_env.py` (strict) — the environment a new session starts with:
  `SessionHost` contains the checkout and the recipe's launch facts;
  `session_environment` drops `VIRTUAL_ENV` for a session outside the checkout,
  exports the owner's alias when assigned, and hands the launch facts to the PTY service.
- `meiva/shell/background.py:start_host` — runs a background command in a session the
  agent host allocates; the host delivers the completion notice. A run that fails after
  its session exists removes the launch file and kills the session, whatever step failed.
- `meiva/shell/background_plan.py` (strict) — the log-flush constants a background run's
  line is built from and the launch file that carries that line. `background.py` builds the
  line itself (`host_background_line`): the command, its log tee, the `[exit N]` marker and
  the host completion call when the host issued a completion token.
- `meiva/shell/foreground.py`, `command_plan.py` (strict) and `follow.py` — a foreground command
  that can [move to the background](auto-background.md) while it runs.
- `meiva/shell/log_ring.py` (strict) — where the logs live and which ones the per-workspace
  ring evicts; live-session logs survive the cap.

## Tests

The pure planners (`session_plan`, `session_env`, `background_plan`, `log_ring`) and the line a background
run executes are tested with values and a real bash in `tests/components/meiva/sdk/shell/tests`.
The host side of a session, its allocation, deadline and completion, is tested with the
agent host in `meiva_meta_harness/agent_host/invocation/host_runtime/tests`.
