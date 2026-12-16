# Process database gate

`base/db/code_version_gate.py` defines `ProcessDbGate`, which owns the process database
identity and session restore configuration across pooled Postgres sessions.

## Code version & Application name

`base/native_process/code_version.py` (standard library only): the number of
first-parent commits reachable from the commit the process loaded
(`git rev-list --count --first-parent <sha>`), from `loaded_commit`'s boot capture
and never from the checkout as it later became, cached for the process lifetime.
A sealed release tree carries the count in its `.meiva-release.json`, computed by
the stager from a full clone, and the capture keeps it, so a release needs no
history. A tree that is neither raises `CodeVersionError`; nothing substitutes
`0`.

`pool()`, `async_pool()` and pooled `connect()` start every connection with
`application_name = meiva:<process>:v<version>` (`ProcessDbGate.application_name`),
resolving the version at construction so a tree without git fails there, on the
caller's thread. PgBouncer's `SHOW CLIENTS` lists these names.

Runtime ownership transactions append ` lock=<agent-id>:<function>` to the
backend's `application_name` before taking the agent row lock. Inspect
`pg_stat_activity.application_name` for both the waiter and blocker during
contention. The prefix identifies the process and code version. The suffix
uses the numeric agent ID and a Python function name and lasts until the
transaction ends. PostgreSQL's 63-byte limit is applied to the ASCII suffix
after reserving the complete prefix. When the delimiter does not fit, the
session keeps the prefix alone. The forward-migration writer census reads
the version from the prefix.

## The session restore schedule

`base/db/connections.py` runs the baseline-session restore on every pooled dial,
pool-backend creation and borrow (`_restore_pooled_session` and its async twin).
Its statements re-apply the statement ceiling and the connection's
`application_name` that `RESET ALL` cleared; on a borrow where
the process is subject to the gate, the same restore statement reads the current
minimum on every checkout. A version below the minimum logs both versions and
exits with code 78 before handing out the connection.

Daemon schema startup also checks the minimum using the same process gate.
The ordinary migration applier checks it before changing schema or tracking
history. Starts and ordinary releases leave the minimum unchanged. Before the
first forward migration, the authorized apply publishes the lower bound for the
reviewed compatible release after verifying the fleet as described in the
[forward migration procedure](../../deploy/schema/docs/migrations.md#forward-migrations-during-a-mixed-version-rollout).

## Exemptions

- Direct connections (`direct=True`: administrator, migration applier, `pg_dump`) and
  `connect_url` targets. Application dials still carry the loaded process identity and version.
  Startup and migrations explicitly check compatibility at their entry points.
- The `meiva` CLI: one `cli.database.OperatorDatabaseFactory` retains an explicitly
  exempt gate for its command; the reason was the retired cluster stop, which had to
  drain agents on a stale host. Its ordinary and scratch-URL builders share that owner and dial as
  `meiva:cli` without resolving Git. Service entries retain their own nonexempt gates.

Tests: `base/native_process/tests/test_loaded_commit.py` (the count, on real repositories),
`base/db/tests/test_connect_helpers.py` (per-checkout restore against a fake and real Postgres),
`tests/components/cli/test_pgbouncer_wire.py` (the name in a real PgBouncer's client list).

Parent: [infrastructure utilities](../../docs/infrastructure-utilities.md).

## Explicit process composition

`ProcessDbGate` is the gate owner supplied by an executable entry point. The
entry retains one instance across its independent `Database` handles, lazy
handle factories and sync/async pools. Pool configure and check callbacks retain the same identity and always check the floor.

The entry supplies the version reader of its captured loaded image, the existing
process label and the CLI exemption posture. Version resolution remains lazy;
a service's reader must resolve the captured SHA, never the checkout's later
HEAD. An exempt CLI does not resolve a Git version to name or restore a session.
