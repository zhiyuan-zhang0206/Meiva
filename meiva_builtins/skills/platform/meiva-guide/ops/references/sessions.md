# Host sessions

Read this reference only for the task or mode selected by the skill entrypoint.
Run command examples from the original skill directory unless they specify
another working directory.

The host's PTY service owns agent shells and watchers. Launchd owns the host
and sidecar jobs on macOS. The host manages agent turns separately from shell
sessions.

### Session naming and storage

Agent shells use `meiva-agent-<id>-shell-<n>[-<name>]`. Background watchers add
`-watcher`. Read shell transcripts on their host at
`<meiva_home>/logs/<session-name>.out.log`.

`meiva logs retention` prunes managed logs. Without an age flag it keeps the
configurable 14-day fallback. Deployment jobs use `--family-days` for 15 days of
agent logs, 7 days of named PTY shell transcripts and snapshots, 30 days of
ops/watchdog logs, and 3 days of other service logs. See
`meiva_meta_harness/cli/commands/observability/docs/log-maintenance.md`.

### Environment and lifetime

PTY shells use the `AGENT_SHELL` recipe in the process table. They take their
homes and proxy settings from the PTY service. Launch facts travel in the
request body, and credentials are resolved at their consumer.

PTY sessions survive agent turn completion and agent-host restarts. A session
ends when its shell exits, when it is killed explicitly, or when its service
or machine stops. After a service crash, the next service start sweeps
leftover shell processes using the ledger.

See `meiva/support/sessions/docs/session-backend.md` for the backend contract.
