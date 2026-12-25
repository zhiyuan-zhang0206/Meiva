# Environment owners

[`processes.py`](../../../../base/host/env/processes.py) is the one process-environment owner: a closed
recipe table and the builder that copies only a row's OS keys and
validated launch facts. Every host-launched or host-spawned child (host, deploy, deploy child,
detached deploy, Meiva Harness, exec child, SDK process, external CLI/probe, schedule, schedule
job, agent shell, web, sidecar, permissions helper/child, MCP wrapper/child, external
bridge, browser companion, Chrome, generic tool, shell command and desktop) has one recipe row. HOME
is always the validated user account home, host home and Meiva home are separate explicit fields,
and no credential name can be emitted: the [host credentials reader](../../../../meiva/support/credentials.py) validates
the file named by `host.json` against `CREDENTIAL_NAMES`. The deployed host unit projects the typed proxy
configuration through the host recipe before the turn launchers derive their
child recipes, while `closed_cli_environment` removes each external CLI's own ambient-auth and
config-dir variables from the explicit child environment. Probes use the
same recipe as the session they stand in for. There is no fork process kind.

## Process lifecycle

`base/host/env/process_lifecycle.py` owns the closed `ProcessKind`/`SidecarKind` vocabulary and is
the pure lifecycle owner on the same process table; callers import those two enums from this module,
not from `processes.py`. Every `ProcessKind` row (and every harness/sidecar variant the environment recipes parameterize) has
exactly one `Lifecycle` record, checked at import time; an unknown kind, a missing or extra
harness/sidecar, or an invalid stop spec fails fast with `ValueError`. Its columns are:

- `group`: `OWN_SESSION` (the default session leader: `start_new_session`, `POSIX_SPAWN_SETSID`
  or `pty.fork`), `OWN_GROUP` (leads a new process group in the launcher's session), `INHERIT` (stays in the parent's process group, never group-signalled),
  `UNIT_GROUP` (a launchd unit's own process), `SDK_OWNED` (a third-party SDK spawned it),
  `PTY_SESSION` (a pty.fork shell) or `EXTERNAL` (not spawned by Meiva).
- `stop`: a `StopSpec` with the optional protocol request (`stdin_eof`, `sdk_close`,
  `pty_close`), the stop signal, the kind's grace, the kill signal and bounded kill wait, the
  target (`group`, `pid`, `observed_tree`) and an optional cancel signal. Per-kind grace values
  are table data (exec 2 s with SIGINT cancel, pty shell 5 s/3 s, browser companion 20 s,
  schedule 0 s, probes 2 s, default 5 s); `INHERIT` and `UNIT_GROUP` rows may never target the
  group they share with a parent or unit. The PTY adapter uses `pty_stop_plan` for service
  shutdown and direct child reaping. It keeps ownership of terminal foreground
  groups, `waitpid` and descriptor cleanup.
- `timeout`: `caller` or a named deploy policy; `deploy_timeout_s(operation)` owns the deploy
  ceilings: preflight 60 s, git 300 s, uv/pnpm 1800 s, detached rollout 3600 s.
- `fd_limit`: `INHERIT` (launchd's 256 propagates) or `DAEMON_FD_LIMIT` (10240) only for `HOST`
  and the `pty-sessions` sidecar; `apply_fd_limit(kind)` applies it at the process entry.
- `unit_policy`: the kind's canonical LaunchAgent lifecycle keys.
  `unit_lifecycle(kind)` returns the service shape (`KeepAlive`, `RunAtLoad`, `ThrottleInterval`
  5, `ExitTimeOut` 30) for host, web, sidecars and external bridge, the transient deploy shape
  (`KeepAlive` false, `RunAtLoad` true), or the permissions-helper shape (`RunAtLoad` true,
  `KeepAlive {SuccessfulExit: false}`); a non-unit kind raises `ValueError`.
- `nice`: `None` (inherit caller priority) or an integer in `0..19` to lower scheduling priority
  after spawn. Agent workload rows (`MEIVA_HARNESS`, `EXTERNAL_CLI` for every external harness,
  `EXEC_CHILD`, `SCHEDULE`, `SCHEDULE_JOB`, `AGENT_SHELL`, and `SHELL_COMMAND`) declare `WORKLOAD_NICE` (`10`)
  so CPU bursts do not starve `Interactive` control-plane jobs (`HOST`, `WEB`, sidecars) or
  `EXTERNAL_PROBE` availability/model probes, which keep `nice=None`.

Pure plans: `spawn_plan(kind, harness=..., sidecar=...)` derives session ownership only from
`group == OWN_SESSION`, group ownership only from `group == OWN_GROUP`, and exposes `nice`
(launchers may not pass `start_new_session`, `process_group`, `preexec_fn`
or `creationflags`); `stop_plan(kind, reason, ...)` returns the effective stop spec (cancel uses
the table's cancel signal when one is declared); `lifecycle_for`, `fd_limit` and `unit_lifecycle`
read the same rows.

`base/host/env/lifecycle.py` executes those plans. `apply_spawn_nice(pid, plan)` applies
`plan.nice` after spawn (never `preexec_fn`): it uses `os.PRIO_PGRP` only when the plan created
an own session or group and the OS confirms `pid` leads a group distinct from the caller's,
otherwise lowering only `pid` via `os.PRIO_PROCESS`. It only lowers priority
(`max(current, target)`) and treats vanished, refused, or unexpected OS errors as non-fatal.
`run_bounded` (via `on_spawn`), `spawn`, `spawn_logged`, and the direct `spawn_plan(...)`
launchers call `apply_spawn_nice` after creating the child. `run_bounded` uses the kind's spawn and timeout
stop plans and preserves partial output in `TimeoutExpired`. Tools and deployment commands
inherit their enclosing process group. On timeout they signal the observed process tree, leaving
siblings in the enclosing group alone. Login, model, and balance probes run in their own session
and apply the probe stop plan. `spawn_logged` opens the log and starts an independent session for detached deploy and Chrome. `signal_target` signals one owned group, pid or
observed tree; `stop` / `stop_process` execute a stop plan (optional request, signal, grace,
kill, bounded wait, reap) and leave protocol/SDK/pty close requests in their adapters;
The host deploy unit renderer reads `unit_lifecycle(kind)` directly; the external bridge and
permissions helper plists read their own rows the same way. The schedule engine uses its row for
session creation, stop and recovery of the saved PGID. Schedule jobs inherit that session and
run bounded one-shots against a closed OS environment.

The browser keeper stops its companion and leaves Chrome running in its own
session. The next keeper adopts a healthy Chrome by its profile token and can
reap the identified process tree if the CDP endpoint is wedged.
The MCP daemon owns its stale-socket and daemon identity checks. MCP stdio children are spawned in a separate POSIX session
and stopped through their SDK context. Browser MCP bounds that close using
the owner plan. The keeper, browser MCP, computer MCP and shared MCP daemon
use the signal helpers in `base/daemon/shutdown.py`.

[`health_ports.py`](../../../../base/host/env/health_ports.py) defines the health services and their override fields.
[`port_table.py`](../../../../base/host/env/port_table.py) supplies their default port numbers.
Composition roots can read the live environment through [`registry.py`](../registry.py)
before passing explicit inputs to the process table.
A shell command that may [move to the background](../../../../meiva/shell/docs/auto-background.md)
leads its own group and stops itself when its lifeline closes.
PTY shells, one-shot SDK shell commands and helper children use their closed
process recipes. The PTY service supplies homes and proxy settings while its
request contributes declared launch facts and OS fields.

## Related owners

- [Host configuration topology](../../../../docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md) — launch specs, `host.json` bootstrap and agent settings.
- [Host primitives](../../docs/host.md) — host primitives.
- [Reachability and credentials](../../../../docs/conventions/data/reachability-and-credentials.md) — the credential-file delivery contract.
