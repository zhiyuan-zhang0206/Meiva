# Disaster recovery

This matrix states the current recovery promise. A backup is not recovery
proof: the named exercise must complete successfully before its path is treated
as usable. Never restore an artifact over a database a running host has open.

| Asset | Backup or recovery media | RPO / RTO declaration | Exercise frequency |
| --- | --- | --- | --- |
| Host database: `state/host.db` (agent registry and aliases, host schedules and MCP event subscriptions) | A user-made SQLite online-backup copy; an update takes none. Meiva schedules no off-machine copy; losing the host's disk loses these too, so the user keeps copies on other cluster Macs. | RPO: the last user copy. No automated schedule is declared. RTO: restore the file and restart the host. Much of this database is an index that can be rebuilt from the agent databases. | Restore a copy into a scratch home before relying on it. |
| Agent state: `state/agents/<uuid>/agent.db` (inbox, projected turns, publications, schedule claims and authority bindings) | User-made SQLite online-backup copies. Copy each agent database and its harness record during the same downtime. | RPO and RTO as above, per agent. An in-flight turn is ephemeral and resumes only from a completed checkpoint after restart. | Open a restored copy read-only and verify a projected turn and its timeline entries. |
| Harness record: `state/agents/<uuid>/meiva_harness.db` (checkpoints, checkpoint blobs and writes, consumed inputs) and `model_calls.db` beside it (model calls the Host may not have booked yet) | User-made SQLite backup copies paired with the corresponding agent database. | RPO: the last paired copy. RTO: restore the pair while the host and harness are stopped. | Open the pair read-only and inspect a checkpoint and its consumed input. |
| Secondary files: `turn-activity.sqlite3`, `state/shells.sqlite3`, `state/runtime-overrides.sqlite3`, `state/runtime-changes.sqlite3`, the configured browser-session database and the computer audit database | User-made SQLite backups at the files' configured paths. | RPO: the last user copy. RTO: restore with the respective service stopped. | Open restored copies read-only and verify the schema version. |
| Configuration: `~/.meiva/host/host.json`, the unified bearer token file (`meiva.token`) and host identity | A copy of the files and source-controlled installation inputs | No automated configuration RPO/RTO is declared. A rebuild needs the preserved `meiva.token` and a user-led host setup; `host.json` and `host.db` carry the known hosts, registry and fleet aliases. | Verify the token copies during every recovery exercise and cluster-change review. |
| Code | The merged Git history and the releases staged under the host home (`current` and `previous`) | RPO: merged commits. RTO: a manual out-of-repo repair of a failed release, or stage and activate again; no wall-clock SLO is declared. | Every activation health-checks the new release; a failed one stays where it stopped. |

## Taking a copy

Use the SQLite online backup API or stop the database owner before taking a file copy: in WAL mode the committed state is split across the main file, `-wal` and
`-shm`. The `sqlite3` shell provides `.backup`. Copy the result to
another cluster Mac over the Tailscale network
([reachability](reachability-and-credentials.md)). Before the host runs a restored agent
database again, confirm this host's registry has a row for the agent and no other peer's
does.

## Restore procedure

Stop the host, move the damaged database and its `-wal` and `-shm` files aside, put
the restored file in place, and start the host; do not restore into a live database.
For restoring `host.db` and `agent.db` from a SQLite backup, see
[`cluster-data`](../../../meiva_builtins/skills/platform/meiva-guide/cluster-data/SKILL.md).
A failed update stays where it stopped ([graceful maintenance](../operations/graceful-maintenance.md));
the repository restores nothing, and returning to `previous` is a manual procedure outside it
([runbook](../runbook.md#updating-a-networked-cluster)).
A schema-changing release needs a database copy the user took before the update.
Follow the [schema transition guide](schema-transitions.md) to restore both code
and databases with the host stopped. There is no point-in-time recovery.
