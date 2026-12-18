# Local log maintenance

`meiva logs rotate` copytruncates top-level `$MEIVA_HOME/logs/*.out.log` files
when they reach 64 MiB or their mtime's UTC date differs from today. A zero-byte
file never triggers: there is nothing to archive, and a stale empty log would
otherwise produce a fresh empty archive every day. Already dated
`*.out.log.YYYY-MM-DD` archives are left alone. The archive suffix is today's UTC date; an existing archive makes that file a
same-day idempotent no-op. Copytruncate preserves the live path and inode, so a
writer keeps its open file descriptor.

`meiva logs retention` removes expired allowlisted files from the top level of
`$MEIVA_HOME/logs` plus the nested computer-use snapshot dir
`$MEIVA_HOME/logs/computer/snapshots/`. The allowlist covers agent-main
`meiva-agent-<id>.out.log`, named PTY
`meiva-agent-<id>-shell-<n>-<name>.{out,host}.log`, every service
`meiva-*.out.log`, Loguru rotations named
`<service>.YYYY-MM-DD_HH-MM-SS_<pid>.log`, the dated service archives
created by `meiva logs rotate`, and computer-use snapshots `agent-<id>-<stamp>.png`
(7 days). Rotation stays top-level-only; retention reads the fixed roots above
without general recursion, and neither command follows symlinks; retention also
skips every file held open by a visible process.

Preview the exact paths, UTC mtimes, sizes, and total bytes before deleting:

```bash
meiva logs rotate --dry-run
meiva logs rotate
meiva logs retention --dry-run
meiva logs retention
meiva logs retention --older-than 21
meiva logs retention --family-days agent=15,shell=7,gateway=30,ops=30,watchdog=30,snapshot=7,other=15 --dry-run
```

The age is a positive integer number of days. `--older-than` and
`--family-days` are mutually exclusive. Without either flag, the global
threshold is `LOG_RETENTION_DAYS` (14 days). `--older-than`
is the explicit global override. `--family-days` activates the C baseline:
agent-main, `meiva-agent-*` service stdout, `agent_host` (the per-turn agent
runtime), and their archives 15 days; named PTY shell transcript/host files and
computer-use snapshots 7 days; `gateway*`, `ops*`, `meiva-root` / `root` (the root
supervisor's own log), `browser-mcp` / `computer-mcp` (the per-machine MCP daemons,
a handful of 4-140 KB files each), and `*-watchdog` / `*_watchdog` service files
and rotations 30 days; all other service archives 15 days. The
catch-all is a safety net, not a short leash: a service that lands there is a
mapping todo, and the run names it (see below). The rotation shape also admits
underscores, so
`delivery_watchdog` is in the watchdog family. Supply only the family values
that differ; omitted values retain that baseline. In a mapping, `default=N`
aliases `other=N` for the catch-all service family.

Dry-run candidates include their family and selected days, followed by one
`retention_family` line per policy family (including zero-candidate families)
with its candidate count, days, and bytes. A file exactly at its cutoff is
retained (`mtime < cutoff` is deleted). Delete failures are reported per path on
stderr, remaining candidates are attempted, and the command exits nonzero if any
inspection or deletion failed.

Both modes then print one `retention_catch_all` line naming the services the map
does not cover, for example
`retention_catch_all\tservices=browser-mcp\tdays=15\tfiles=3`. It counts every
allowlisted service file the scan read, at any age, not only the ones expiring
today: a mapping todo has to be visible on the day a service first writes a log,
not `other` days later. `services=-` is the explicit "nothing is unmapped"
reading.

No scheduled job runs these commands: an operator runs rotation and then retention
by hand. Diagnostic output from supervisor-owned units has a separate lifecycle under
the root run directory. See Diagnosing a unit exit for its location and rotation policy.

The host's own log is the rotated JSON-lines file `<host home>/logs/host.jsonl`; read
it with `tail`, `grep` or `jq` on the host:

```bash
tail -n 100 ~/.meiva/host/logs/host.jsonl
jq -c 'select(.level == "ERROR")' ~/.meiva/host/logs/host.jsonl
```

The emitter wiring behind that stream, the unified `events` schema (and its
legacy `agent_events` mirror), and the monthly partitioning are in [the logging owner](../../../../base/log/docs/log.md).
