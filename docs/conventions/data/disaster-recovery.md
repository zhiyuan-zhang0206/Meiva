# Disaster recovery

This matrix states the current recovery promise. A backup is not recovery
proof: the named exercise must complete successfully before its path is treated
as usable. Never restore an artifact over a database a running host has open.

| Asset | Backup or recovery media | RPO / RTO declaration | Exercise frequency |
| --- | --- | --- | --- |
| Host database: `state/host.db` (directory, due-schedule indexes, authorization state, node-owned schedules) | The pre-activation backup that `host activate` takes of the host's configuration and state databases, plus any operator-made SQLite online-backup copy. Meiva schedules no off-machine copy; losing the host's disk loses these too, so the operator keeps copies on other cluster Macs. | RPO: the last activation backup or operator copy. No automated schedule is declared. RTO: restore the file and restart the host. Much of this database is an index that can be rebuilt from the agent databases. | Restore a copy into a scratch home before relying on it. |
| Agent state: `state/agents/<uuid>/agent.db` (inbox and outbox, checkpoints, schedule claims, transfer journal, timeline index) | The same pre-activation backup, plus operator-made SQLite online-backup copies. Each file is one agent's atomic boundary, so a copy is per agent. | RPO and RTO as above, per agent. An in-flight turn is ephemeral and resumes only from a completed checkpoint after restart. | Open a restored copy read-only and read a checkpoint sample. |
| Configuration: `~/.meiva/host/host.json` (a legacy `node.json` is still read), the operator token file, host identity and signed membership | The pre-activation backup, the operator's escrow of the operator key and token, and source-controlled installation inputs | No automated configuration RPO/RTO is declared. A rebuild needs the escrowed operator key and an operator-led enrolment. | Verify the escrow during every recovery exercise and cluster-change review. |
| Code | The merged Git history and the releases staged under the host home (`current` and `previous`) | RPO: merged commits. RTO: `host rollback` for a bad release, or stage and activate again; no wall-clock SLO is declared. | Every activation health-checks the new release and restores the previous one on failure. |

## Taking a copy

Never copy `host.db` or an `agent.db` with a plain file copy while the host is
running: in WAL mode the committed state is split across the main file, `-wal` and
`-shm`. Use the SQLite online backup API (the `sqlite3` shell's `.backup` command or
Python's `sqlite3.Connection.backup`), or stop the host first. Copy the result to
another cluster Mac over the Tailscale network
([reachability](reachability-and-credentials.md)). Before the host runs a restored agent
database again, confirm its registry `host_node` names this host and no other peer
hosts that agent (see
[peer-owned runners](../../future/runner-local-authority.md)).

## Restore procedure

Stop the host, move the damaged database and its `-wal` and `-shm` files aside, put
the restored file in place, and start the host; do not restore into a live database.
For restoring `host.db` and `agent.db` from a SQLite backup, see
[`cluster-data`](../../../meiva_builtins/skills/platform/meiva-guide/cluster-data/SKILL.md).
`host activate` also restores the previous release automatically when the new
release fails its health probe ([graceful maintenance](../operations/graceful-maintenance.md)),
and `host rollback` returns to the previous release by hand.
A schema-changing release requires its matching database backup for rollback.
Follow the [schema transition guide](schema-transitions.md) to restore both code
and databases with the host stopped. There is no point-in-time recovery.
