# Schema Migrations (baseline + deltas)

## Two places, one schema

- **`db/schema.sql`** — the squashed **baseline**: the full current schema a
  fresh DB bootstraps from, and the source of truth for what the schema is now.
  `base.cluster.provision_database` applies it to each cluster's own database
  (created owned by the cluster's role, applied by the administrator acting as
  that role so every object is role-owned); tests build standalone DBs the same
  way. It stamps
  the sentinel `00000000T000000_baseline` and current reset anchor
  `20261101T170000_schema-baseline` into `schema_migrations`.
  **A schema change must be reflected here in the same commit.**
- **`migrations/YYYY/MM/DD/HH/YYYYMMDDTHHMMSS_<kebab-name>.sql`** — post-baseline deltas. There
  are no down migrations; a merged migration name and its SQL bytes are immutable; directory-only moves retain both
  (`lint_migrations.py`, checked against the merge-base with `origin/main`).

## Applied set, not a version number

`base.deploy.schema.migrations.apply_pending_migrations` applies every file whose **name** is
not yet in the DB's applied set, in name (≈ chronological) order. Each file runs
as a single transaction; the **runner INSERTs the file's name into
`schema_migrations`** on completion (migration files must NOT insert
themselves — a self-insert would collide on the primary key) — `name TEXT
PRIMARY KEY`, a **set**, not a high-water integer.

That is the whole point of the timestamp prefix (second-precision UTC,
`date -u +%Y%m%dT%H%M%S`): names are collision-free by construction, so parallel
branches never fight over "the next number" and a merge cannot produce two
migrations claiming the same slot.

## Who dials

On a locally owned data plane the applier connects as the administrator acting
as the schema owner (`base.cluster.dataplane.pg_admin.local_owner_authority`): the OS user over
the home's owner-only Unix socket, custody-checked against the home's
postmaster, with `role=<owner>` as a startup option. Objects stay owner-owned,
privilege checks see only the owner's rights, the dial bypasses PgBouncer (the
session advisory lock survives) and carries no statement ceiling. The owner's
own login is never used. Ordinary startup on a remote-managed plane uses the
configured provider URL without a statement ceiling.

## Only the gateway unit may apply

A cluster's schema belongs to the unit that owns its data plane. Every other host
in a split deployment points `MEIVA_DB_URL` at that same central Postgres, so
without a rule any of them could migrate it out from under the gateway — which
then boots into `CodeBehindSchema` and rejects every agent.

`apply_pending_migrations` therefore reads the cluster's identity from the DB
(`machine_units` rows with `serve_gateway`) and refuses unless the executing
checkout claims the same `(machine_name, home)`. The lifecycle composition passes
its resolved home and checkout migration directory as required inputs, together
with the machine-name reader. The claim obeys the rule that a
home carrying its own `<home>/source` checkout is changed only by that checkout
(`home_checkout_error`): a process that inherited `MEIVA_HOME` from another cluster's
environment has that cluster's DB URL *and* its home, while still carrying its own
`migrations/`, and the checkout rule is what refuses it.

The ordinary mutation authority check runs only when something is actually pending, so an agent-runner's
ordinary `meiva start` — which calls this and applies nothing — is unaffected. An
empty `machine_units` means a fresh birth (step 2.5 migrates before step 3
registers the unit) and is allowed.

Migration readers require their directory explicitly; `MIGRATIONS_DIR` owns the
running image's path, supplied by CLI, status and startup composition. The
`assert_schema_current(db_url)` startup door supplies that same image path.
Checkout enumeration is Git-bound. Integer-keyed history fails before mutation.

Rationale and the rejected alternatives:
[2026-07-31-migrations-are-gateway-only](../../../../docs/decisions/data/database/2026-07-31-migrations-are-gateway-only.md).

## Reset generations

Frozen inventories, atomic convergence, restore requirements, and reset rollback
floors: [Schema reset generations](reset-generations.md).

## Version assertion is bidirectional

Every long-running process with schema startup admission (gateway / agent-host / ops / labeler) calls
`base.deploy.schema.migrations.assert_schema_current(db_url)` at startup:

| Condition | Exception | Meaning |
|---|---|---|
| DB applied < code required | `SchemaVersionMismatch` | the normal "migration not run yet" |
| DB has unknown applied migration names without a rollback-safety proof | `CodeBehindSchema` | this host missed a rollout — local **code** is stale |

`CodeBehindSchema` refuses startup. No watchdog or automatic updater repairs the
code/schema mismatch; the operator must establish a compatible image and schema.

The startup check, migration planner and fleet preflight accept an unknown
expansion when its ledger row has boolean `rollback_safe = true`. A ledger
without that field has the original strict behavior. Known migrations and reset
inventory still follow their original requirements. The raw ledger retains the
expansion's name for a later upgrade. Startup, migration planning and fleet
preflight read the ledger and minimum code version in one read-only,
repeatable-read transaction. The migration writer verifies each registered SQL digest before committing the
proof in the same transaction as the DDL.

Startup schema connections dial through `base.db.connect_url()`, whose
transport posture includes a 5s `connect_timeout`, so dropped packets raise a
bounded connection failure rather than leaving startup blocked on the OS TCP
retransmission timeout.

## Notes

- Ordinary pending migrations are applied as
  a step of `meiva start`, early in boot — after Postgres is up and before the
  assertion — so any restart crossing a schema change catches the DB up.
- A migration that changes a trigger or function body must add an exercise line
  to `scripts/ci/test_migrations_apply.sh`: `CREATE OR REPLACE FUNCTION` does **not**
  validate PL/pgSQL column references at apply time, so a body bug surfaces only
  when the trigger actually fires — one such bug passed lint, pytest, and the
  apply itself, and was caught only by a real cross-machine force-terminate in
  production.
- Review test for a new migration: running `db/schema.sql` on a fresh DB, and
  running the baseline plus all post-baseline migrations, must converge to the
  same schema.

Contributor steps and validation commands: [database migration guide](../../../../db/docs/migrations.md).

## Key Dependencies

- [Base Library](../../../docs/base.md) — the base-layer overview
- [CLI](../../../../cli/docs/cli.md) — `meiva start` and `meiva update`, which apply and roll back

The daemon-shutdown child in `tests/schema_gate.py` deliberately replaces
schema admission so the signal test does not dial a live cluster. It exercises
shutdown wiring, not compatibility admission or successful schema validation.

## Forward migrations during a mixed-version rollout

The agent-status normalization marker depends on the visibility expansion.
Compatibility code reads historical `terminated` rows as idle and hidden
before either expansion is applied. Apply the data normalization only after
every writer is compatible and the old release has left the rollback window.
Resolve any remaining transfer reservation or unlaunched transfer for a historical
row first. The placement guard refuses a status update while either fence holds.
Normalization sets historical rows to `idling` and `display_to_user = false`
while preserving identity and history. Apply the three lifecycle forward steps
in dependency order before deploying the retirement migration:

1. `20261201T000001_retire-lifecycle-interval-trigger` stops writing intervals.
2. `20261201T000000_agent-status-normalization` normalizes status and settles
   pending inbound rows superseded by an old external terminate.
3. `20261201T010000_retire-legacy-agent-settings` clears the old provenance field
   and legacy settings.

The retirement migration requires all three markers and settled old lifecycle
commands. It consumes remaining fenced inbox rows and leaves claimed restarts
available for the host to finish. Recovery halt state carries forward and keeps
blocking background wakes. The live status contract narrows to `running` and
`idling`. Historical terminate and resurrect commands remain
readable as done rows. The fresh baseline includes all four effects. The legacy
settings marker verifies the cleared field on a pre-retirement database and the
absent column on a retired schema. The column drop requires a coordinated
upgrade with database consumers stopped, since the earlier release requires
the earlier schema.


A compatible release declares each additive migration in
[the forward manifest](../forward_markers.py). The entry binds a migration name,
its dependencies, the SHA-256 of its tracked SQL, and a SQL predicate that returns one Boolean to verify the shared schema
contract. Carry the tracked SQL alongside the manifest. Declare each name and
digest as literal strings so CI can verify the same identity at two revisions.
Publish the manifest in the compatibility release with
`compatible_release=None`, then pin that release's exact SHA in the build that
will run the explicit apply. Every release allowed to start after apply retains the manifest
entry and can verify the resulting schema.

The ordinary start applier defers manifest entries even if the checkout carries
their SQL. Schema startup and fleet readiness accept each applied forward marker
only after checking its dependencies and schema contract. The ordinary gateway
runtime-effects grant and runtime event timestamps wait for the runtime timeline
marker. A fresh database gets the marker from the baseline. On an older database,
the explicit timeline expansion commits the table, timestamp columns and pending
grant together. It also restores the timestamp columns if an older start stamped
their migration before the timeline existed. The record-coordinate migration
follows the usage-queue expansion and commits with that step. A historical
grant stamp from a run without a gateway group remains valid. The normal
authority convergence reconciles its permissions once that role and the table
both exist. An unrecognized marker without a rollback-safety proof
blocks startup and apply. A historical reset deletes only names from its frozen,
complete history under its anchor. Forward markers and their still-required
dependencies survive.

The explicit forward applier runs on the Gateway under the same
`schema_mutation_lock`. Transactional SQL, contract verification, and marker
insertion commit together. PostgreSQL executes the transactional batch in an
atomic PL/pgSQL block with a one-second lock timeout to bound queues on hot
tables. The digest-pinned SQL may use a shorter positive local lock timeout.
Its [SPI execution](https://www.postgresql.org/docs/17/spi-spi-execute.html)
rejects transaction-control statements. A concurrent
index occupies one entry and declares its schema, name, and canonical
`pg_get_indexdef` value. Its SQL file carries exactly this definition with
`CONCURRENTLY` after `INDEX`, and the PostgreSQL extended protocol enforces the
single-statement boundary. Apply holds the
session lock on the verified native owner session. Forward apply refuses
provider access URLs because they do not prove a dedicated backend. The
native owner must be `NOLOGIN` with no other login capable of assuming it.

While holding the schema lock, apply verifies every registered unit then
atomically raises the database floor. It refuses to advance the schema if
PostgreSQL or a live native PgBouncer reports a writer below that floor
or without a version, or if the database holds a prepared transaction. This
includes checked-out PostgreSQL sessions and idle PgBouncer clients without an
assigned backend. Apply checks native custody and listeners even when the
configuration has switched to direct access. An active pooler must supply its
client census. The native read-only monitoring role can stay connected.
Compatible writers can keep working. A refusal leaves the new floor in force
so old pooled clients fail their next checkout. Drain the reported sessions,
resolve prepared transactions, and retry. Coordinate the operation with fleet
topology and deployment changes.

The census uses the loaded process's `application_name` version and the
database-observed role and session identity. It complements verified fleet
process evidence. Shared g0 credentials still permit a manually launched
external pre-gate binary to reconnect outside fleet supervision. Keep those
launchers out of the cutover and retire obsolete operator checkouts before
allowing writes.

Each index entry sets a
positive `lock_timeout_ms` and records its rationale in review. A short timeout
limits contention with live traffic. Apply checks the existing definition
and validity, drops a matching invalid index concurrently and retries the build.
A conflicting definition or failure leaves the marker unapplied. The predicate
and index validity are checked again before marker insertion. The verification
uses a server cursor to enforce a single query that returns exactly one Boolean
row. The apply role must be able to execute the SQL, and predicates must be readable by every
runtime startup role. The migration must grant any new object access it needs.

For a fresh baseline that includes a forward migration's effects, stamp its
name and satisfy its dependencies in the fresh-install path. Keep the original
SQL file for live upgrades. A later feature may use the new objects only after
checking all its required markers and schema contracts.

Before the first apply, follow the
[fleet compatibility procedure](../../../../cli/fleet_update/docs/structure.md#forward-migration-preflight).
