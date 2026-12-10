"""Schema migration runner — framework infrastructure shared by gateway / agent.

Lives in `base/` because gateway / service daemons / agent host
all need to call `assert_schema_current()` at their entry points for
schema sanity; unrelated to the agent SDK (`meiva.*`); we do not want
gateway processes reverse-depending on the `meiva` package.

Long-running processes (gateway / agent-host /
labeler) call `assert_schema_current()` early in startup;
a fleet update's `meiva start` applies pending migrations after the checkout
switches.

Migrations are applied as a step of `meiva start`.

Identity model (2026-07-19 timestamp-id + re-baseline cutover):
- File layout: `<repo-root>/migrations/YYYY/MM/DD/HH/YYYYMMDDTHHMMSS_<kebab-name>.sql` — a
  second-precision UTC timestamp prefix + a kebab-case name, body is raw SQL
  (`apply_pending_migrations` auto-wraps in a transaction). There is no down
  migration: a mistake is fixed forward by a new migration. The timestamp makes names collision-free without a
  coordinating counter, so parallel branches never fight over the "next number"
  (the 0060 / 0062 / 0080 collision incidents).
- Tracking is an **applied set**, not a high-water integer: `schema_migrations`
  is keyed by migration NAME (`name TEXT PRIMARY KEY, applied_at`). Apply =
  apply every migration file whose name is not yet in the set, in name
  (≈ chronological) order; an out-of-order merge is handled by definition — each
  name is tracked independently, so there is no contiguity to violate.
- The **baseline** (`BASELINE_NAME`) is a squashed snapshot: `db/schema.sql`
  is the current full schema and stamps this one sentinel row on a fresh DB
  instead of replaying history. `required_migration_set()` always includes it,
  so a DB missing the baseline is "not provisioned".

Design points:
- Startup check **compares but does not apply** — apply is an explicit step of
  the update flow; startup auto-apply races at multi-process start and breaks
  the single-orchestrator invariant.
- Apply is **gateway-only**, enforced against the DB's own identity: a cluster's
  schema belongs to the unit `machine_units` records as gateway-capable, and
  `_assert_migration_authority` refuses any other checkout that reaches the same
  database with pending migrations. Without it, every host sharing a central DB
  (agent-runners, and worktree processes that inherited `MEIVA_HOME`) could
  migrate it out from under the gateway — the 2026-07-31 wedge.
- Each migration runs in one transaction: most PG DDL is transactional; body
  failure rolls back; schema state unchanged.
- The runner INSERTs the name; **migration files must not INSERT themselves**
  (would collide on the primary key). The sole exception: `db/schema.sql`
  fresh-DB bootstrap stamps the baseline row itself and does not go through
  this runner.
- fail fast: dir missing / a filename not matching the timestamp format / a
  duplicate name -> immediately raise a specific subclass, no silent fallback.
  An **empty** `migrations/` is valid now (a release with no delta over the
  baseline).
- validate before kill: `validate_migrations_at_ref()` vets a rollout target's
  migrations/ layout from git (no checkout, no DB) so a duplicate / malformed
  name is refused while the cluster still serves its current code -- instead of
  the loader only catching it at boot, after every service has been stopped.
- git tracking is the source of truth for what may be applied: a migration file
  that git does not track is warned about and skipped (2026-08-07 incident: a
  migration written into the running checkout's migrations/ without a commit
  was auto-applied by the watchdog's self-heal, wedging the cluster). The
  loader fails closed — if the repo root is not a git worktree it refuses to
  enumerate rather than apply files it cannot verify.
"""

from __future__ import annotations

import contextlib
import re as re
import subprocess as subprocess
from collections.abc import Callable, Generator, Mapping
from collections.abc import Iterable as Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus

from base.cluster.dataplane.pg_admin import OwnerAuthority
from base.cluster.machine import MachineNameMissing
from base.db import connect_url
from base.db.code_version_gate import ProcessDbGate, read_minimum_code_version
from base.db.rows import query_all
from base.deploy.schema.forward_apply import (
    apply_forward_sql,
    require_dependencies,
    verify_forward_contract,
)
from base.deploy.schema.forward_fence import (
    DEFAULT_MAX_UNNAMED_ATTEMPTS,
    DEFAULT_UNNAMED_RETRY_DELAY_S,
    raise_minimum,
    require_drained_writers,
)
from base.deploy.schema.forward_markers import (
    FORWARD_MIGRATIONS,
    RUNTIME_RECORD_USAGE_PENDING,
    RUNTIME_TIMELINE_INDEX,
    ForwardMigration,
    forward_by_name,
)
from base.deploy.schema.migration_errors import CodeBehindSchema as CodeBehindSchema
from base.deploy.schema.migration_errors import (
    MigrationAuthorityMismatch as MigrationAuthorityMismatch,
)
from base.deploy.schema.migration_errors import MigrationCatalogError
from base.deploy.schema.migration_errors import MigrationError as MigrationError
from base.deploy.schema.migration_errors import MigrationFailed as MigrationFailed
from base.deploy.schema.migration_errors import MigrationHistoryGap as MigrationHistoryGap
from base.deploy.schema.migration_errors import MigrationLayoutError as MigrationLayoutError
from base.deploy.schema.migration_errors import SchemaVersionMismatch as SchemaVersionMismatch
from base.deploy.schema.migration_history import RESET_ANCHOR, RESET_INVENTORY, reset_history_names
from base.deploy.schema.migration_history import V010_PRE_RESET_SET as V010_PRE_RESET_SET
from base.deploy.schema.migration_layout import BASELINE_NAME as BASELINE_NAME
from base.deploy.schema.migration_layout import FILENAME_RE as FILENAME_RE
from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.migration_layout import STEM_RE as STEM_RE
from base.deploy.schema.migration_layout import assert_unique as assert_unique
from base.deploy.schema.migration_layout import git_probe as git_probe
from base.deploy.schema.migration_layout import list_migration_files as list_migration_files
from base.deploy.schema.migration_layout import migration_stem as migration_stem
from base.deploy.schema.migration_layout import required_migration_set as required_migration_set
from base.deploy.schema.migration_layout import (
    tracked_migration_paths as tracked_migration_paths,
)
from base.deploy.schema.migration_layout import (
    unreadable_migration_files as unreadable_migration_files,
)
from base.deploy.schema.migration_layout import (
    untracked_migration_files as untracked_migration_files,
)
from base.deploy.schema.migration_layout import (
    validate_migration_layout as validate_migration_layout,
)
from base.deploy.schema.migration_layout import (
    validate_migrations_at_ref as validate_migrations_at_ref,
)
from base.deploy.schema.rollback_proofs import ROLLBACK_PROOFS
from base.host.net.resilience import retry_sleep
from base.log import logger
from base.paths.home import home_checkout_error

# Fixed key for the Postgres advisory lock that serializes the whole apply loop
# (see `schema_mutation_lock`). Arbitrary but stable cluster-wide; ASCII "AVMI".
MIGRATION_LOCK_KEY = 0x41564D49
RUNTIME_EFFECTS_GATEWAY_READ = "20261204T111951_gateway-read-runtime-effects"
RECORD_COORDINATES = "20261210T200915_reanchor-record-coordinates"
_RUNTIME_EVENT_TIMESTAMPS = "20261204T052113_runtime-event-timestamps"
_ORDINARY_EXPANSION_DEPENDENCIES = {
    _RUNTIME_EVENT_TIMESTAMPS: RUNTIME_TIMELINE_INDEX,
    RUNTIME_EFFECTS_GATEWAY_READ: RUNTIME_TIMELINE_INDEX,
    RECORD_COORDINATES: RUNTIME_RECORD_USAGE_PENDING,
}


def _schema_migrations_shape(conn: psycopg.Connection) -> str:
    """Classify the DB's schema_migrations table: 'absent' (no table), 'set'
    (applied-set format, keyed by `name`). Unsupported shapes fail before writes."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='schema_migrations'"
        )
        cols = {r[0] for r in cur.fetchall()}
    if not cols:
        return "absent"
    if "name" in cols:
        return "set"
    raise MigrationCatalogError(
        f"schema_migrations has an unrecognized shape (columns: {sorted(cols)}); "
        "expected a `name` (applied-set) column. Restore older databases with "
        "their matching release and upgrade through the pre-reset release first."
    )


@dataclass(frozen=True)
class _AppliedMigration:
    name: str
    rollback_safe: bool


def _applied_migrations(conn: psycopg.Connection) -> list[_AppliedMigration]:
    if _schema_migrations_shape(conn) == "absent":
        return []
    return query_all(
        conn,
        _AppliedMigration,
        "SELECT m.name, (to_jsonb(m)->'rollback_safe' = 'true'::jsonb) IS TRUE AS rollback_safe "
        "FROM public.schema_migrations AS m",
    )


def applied_migration_names(conn: psycopg.Connection) -> set[str]:
    """The complete ledger, including expansions unknown to this checkout."""
    return {row.name for row in _applied_migrations(conn)}


def _applicable_migration_names(
    conn: psycopg.Connection, names: set[str], markers: dict[str, ForwardMigration]
) -> set[str]:
    dependencies = {name for marker in markers.values() for name in marker.dependencies}
    strict = names | RESET_INVENTORY | markers.keys() | dependencies
    return {
        row.name for row in _applied_migrations(conn) if not row.rollback_safe or row.name in strict
    }


def _required_ordinary_migrations(names: set[str], applied: set[str]) -> set[str]:
    return names - {
        name
        for name, dependency in _ORDINARY_EXPANSION_DEPENDENCIES.items()
        if name not in applied and dependency not in applied
    }


def schema_migration_sets(
    conn: psycopg.Connection,
    *,
    migrations_dir: Path,
    manifest: tuple[ForwardMigration, ...] = FORWARD_MIGRATIONS,
) -> tuple[set[str], set[str]]:
    """Return the required and applied sets for this checkout's admission."""
    markers = forward_by_name(manifest)
    names = required_migration_set(migrations_dir=migrations_dir)
    applied = _applicable_migration_names(conn, names, markers)
    required = _required_ordinary_migrations(names - markers.keys(), applied)
    _verify_applied_forward(conn, applied, markers)
    return required | (applied & markers.keys()), applied


def check_schema_version(
    conn: psycopg.Connection,
    *,
    migrations_dir: Path,
    manifest: tuple[ForwardMigration, ...] = FORWARD_MIGRATIONS,
) -> None:
    """Require the ordinary baseline and verify admission of extra markers."""
    required, applied = schema_migration_sets(
        conn, migrations_dir=migrations_dir, manifest=manifest
    )
    missing = required - applied  # DB behind code
    extra = applied - required  # DB ahead of code
    if extra:
        detail = f"DB has {len(extra)} migration(s) this checkout lacks: {sorted(extra)}"
        if missing:
            detail += f"; and is missing {len(missing)}: {sorted(missing)} (divergent)"
        raise CodeBehindSchema(
            f"Schema ahead of code: {detail}. Update this checkout to the cluster's "
            "commit (`meiva update`) and start it again."
        )
    if missing:
        raise SchemaVersionMismatch(
            f"Schema behind code: DB is missing {len(missing)} migration(s): "
            f"{sorted(missing)}. Run `meiva start --all-services` (or this unit's own service selection) (which applies pending migrations) "
            "to catch up."
        )


@contextlib.contextmanager
def schema_admission_snapshot(conn: psycopg.Connection) -> Generator[None]:
    """Read ledger proofs, forward predicates and the writer floor in one snapshot."""
    with conn.transaction():
        _ = conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield


def assert_schema_current(db_url: str, *, gate: ProcessDbGate | None = None) -> None:
    """Convenience function — for long-running daemon startup
    entries: open a short-lived connection and run
    check_schema_version.

    Exceptions SchemaVersionMismatch / CodeBehindSchema /
    MigrationLayoutError pass through; the process entry receives the traceback
    and exits directly; the human/Claude reads the stack and takes over.

    Dials through `base.db.connect_url()` rather than `base.db.connect()`:
    no function in this module reads settings — every other entry point takes
    a `conn` and this one takes `db_url` — whereas `connect()` reads
    `settings.data_plane` and would ignore the argument. Every caller passes
    `settings.data_plane.db_url` — the one URL — which points at the PgBouncer
    pooler when pooling is on; this boot assertion is a read-only SELECT, so
    pooled is fine (only the migration applier needs the direct URL).
    The door carries the cluster's one connect-timeout / keepalive posture.
    `connect_timeout` is the load-bearing part here: this is the FIRST thing a
    daemon does at boot, so against a database that black-holes packets
    (dropped traffic, not ECONNREFUSED — a runner that changed networks, a
    stale route) a bare connect parks the whole boot on the OS TCP-retransmit
    timeout. The daemon then reads
    as "failed to start" while it is really blocked on a socket, and
    `respawn_and_verify` reports it down and respawns another one that wedges
    identically. Bounded at 5s, boot raises the socket error instead.
    """
    with connect_url(db_url, autocommit=True) as conn, schema_admission_snapshot(conn):
        check_schema_version(conn, migrations_dir=MIGRATIONS_DIR)
        if gate is not None:
            gate.observe_minimum(read_minimum_code_version(conn))


@contextlib.contextmanager
def schema_mutation_lock(conn: psycopg.Connection) -> Generator[None]:
    """Hold a Postgres advisory lock for a whole schema-mutation loop.

    Serializes *every* path that mutates the schema — a manual / watchdog
    `meiva start` — on one key, so a second mutator blocks
    until the first finishes instead of racing and losing on the
    `schema_migrations` primary key. It guards the mutation step itself, so even
    the bootstrap `meiva start` is safe without a wider orchestration lock.

    Taken on the **writer connection itself** (`pg_advisory_lock`, session-level),
    so the lock's lifetime is exactly the connection doing the writes: it cannot be
    silently lost while writes continue (a separate lock session could be killed
    out from under a live writer), and it auto-releases if that connection's session
    ends (crash-safe, no TTL needed). Session-level means it spans — and survives
    the commits/rollbacks of — the per-migration transactions the loop opens on the
    same conn; released explicitly on exit, and by the connection closing otherwise.
    Reentrant per session, so the writer's own statements never self-conflict."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
    try:
        yield
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))


# meiva:note
# One gateway-capable unit of the cluster, as `machine_units` records it.
@dataclass(frozen=True)
class _GatewayUnitRow:
    machine_name: str
    home: str


def _gateway_units(conn: psycopg.Connection) -> list[tuple[str, str]]:
    """The `(machine_name, home)` of every unit this DB records as gateway-capable
    — the cluster's own identity, as written by `register_self` at `meiva start`.

    Empty means the DB carries no identity yet: a fresh birth migrates at
    `meiva start` step 2.5, before step 3 writes machine_units. `to_regclass`
    rather than a catch: a missing table on a pre-provision DB is an expected
    state, and probing the catalog keeps the surrounding transaction clean.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.machine_units')")
        row = cur.fetchone()
        if row is None or row[0] is None:
            return []
    units = query_all(
        conn,
        _GatewayUnitRow,
        "SELECT machine_name, home FROM machine_units "
        "WHERE serve_gateway ORDER BY machine_name, home",
    )
    return [(unit.machine_name, unit.home) for unit in units]


def _assert_migration_authority(
    conn: psycopg.Connection,
    *,
    machine_name: Callable[[], str],
    migrations_dir: Path,
    home: Path,
) -> None:
    """Refuse unless this checkout is the gateway unit of the cluster it is about
    to migrate. Raises MigrationAuthorityMismatch naming both identities.

    The executing identity is the process's home (`resolve_meiva_home()`) together
    with the rule that a home carrying its own `<home>/source` checkout is
    changed only by that checkout (`home_checkout_error`): a worktree process
    that inherited `MEIVA_HOME=~/.meiva` has a prod DB URL *and* a prod-looking
    `meiva_home()`, and carries its own `migrations/`, so the checkout rule is what
    distinguishes it.
    """
    units = _gateway_units(conn)
    if not units:
        return
    foreign = home_checkout_error(migrations_dir.parent, home=home)
    try:
        this_machine = machine_name()
    except MachineNameMissing:
        this_machine = "<unset>"
    if foreign is None and (this_machine, str(home)) in units:
        return
    owner = ", ".join(f"{name}:{path}" for name, path in units)
    claim = f"{this_machine}:{home}" if foreign is None else f"{this_machine}:<foreign checkout>"
    raise MigrationAuthorityMismatch(
        f"refusing to migrate: this checkout claims {claim}, but the database's "
        f"gateway unit is {owner}. A cluster's schema is owned by its gateway — "
        f"update the cluster from there. Applying {migrations_dir} would leave the "
        f"gateway's own code behind the schema and wedge every agent boot."
    )


def _squash_reset_history(conn: psycopg.Connection, names: set[str]) -> None:
    """Delete folded tracking rows inside the caller's mutation transaction."""
    logger.info(
        "[migration] squashing {n} applied name(s) into the baseline: {names}",
        n=len(names),
        names=", ".join(sorted(names)),
    )
    with conn.cursor() as cur:
        cur.execute("DELETE FROM schema_migrations WHERE name = ANY(%s)", (sorted(names),))


def _plan_pending_migrations(
    conn: psycopg.Connection,
    *,
    migrations_dir: Path,
    manifest: tuple[ForwardMigration, ...],
    gate: ProcessDbGate | None,
) -> tuple[set[str], list[tuple[str, Path]], set[str]]:
    markers = forward_by_name(manifest)
    files = [
        (name, path)
        for name, path in list_migration_files(migrations_dir=migrations_dir)
        if name not in markers
    ]
    names = {BASELINE_NAME} | {name for name, _ in files}
    idle = conn.info.transaction_status == TransactionStatus.IDLE
    if not idle and gate is not None:
        raise MigrationLayoutError("Gated migration planning requires an idle connection")
    with schema_admission_snapshot(conn) if idle else contextlib.nullcontext():
        applied = _applicable_migration_names(conn, names, markers)
        required = _required_ordinary_migrations(names, applied)
        if gate is not None:
            gate.observe_minimum(read_minimum_code_version(conn))
        squash = _reset_candidates(conn, applied, required, markers)
    unapplied = required - applied
    pending = [(name, path) for name, path in files if name in unapplied]
    return unapplied, pending, squash


def apply_pending_migrations(
    conn: psycopg.Connection,
    *,
    machine_name: Callable[[], str],
    migrations_dir: Path,
    home: Path,
    manifest: tuple[ForwardMigration, ...] = FORWARD_MIGRATIONS,
    gate: ProcessDbGate | None = None,
    rollback_proofs: Mapping[str, str] = ROLLBACK_PROOFS,
) -> list[str]:
    """Apply every git-tracked migration file whose name is not yet in the DB's
    applied set, in name (≈ chronological) order; return the list of names
    actually applied. Untracked files in migrations/ are warned about and
    skipped (see `list_migration_files`).

    Each migration runs in one transaction (`conn.transaction()`);
    body SQL and the INSERT are in the same transaction; failure rolls back
    together -> schema state does not advance.

    When pending mutations exist on an authorized gateway checkout, the loop
    runs under `schema_mutation_lock(conn)` (a Postgres session advisory lock)
    so concurrent mutators serialize cleanly. No-op calls and unauthorized
    non-gateway checkouts exit before taking the session lock so callers
    behind transaction-mode pooling (PgBouncer) never acquire and leak it.

    Exceptions:
        MigrationFailed: SQL failed; `__cause__` is the original psycopg exception.
        MigrationHistoryGap: a pre-reset generation is incomplete.
        MigrationLayoutError: layout broken.
        MigrationAuthorityMismatch: this checkout does not own the cluster.
    """
    _, pending, squash = _plan_pending_migrations(
        conn, migrations_dir=migrations_dir, manifest=manifest, gate=gate
    )
    if not pending and not squash:
        return []
    _assert_migration_authority(
        conn, machine_name=machine_name, migrations_dir=migrations_dir, home=home
    )

    with schema_mutation_lock(conn):
        unapplied_required, pending, squash = _plan_pending_migrations(
            conn, migrations_dir=migrations_dir, manifest=manifest, gate=gate
        )
        if not pending and not squash:
            return []
        _assert_migration_authority(
            conn, machine_name=machine_name, migrations_dir=migrations_dir, home=home
        )

        resetting = RESET_ANCHOR in unapplied_required
        if squash and not resetting:
            with conn.transaction():
                _squash_reset_history(conn, squash)

        for name, path in pending:
            _apply_migration(
                conn,
                name,
                path,
                squash if name == RESET_ANCHOR else set(),
                proof=rollback_proofs.get(name),
            )
        return [name for name, _ in pending]


def _reset_candidates(
    conn: psycopg.Connection,
    applied: set[str],
    required: set[str],
    markers: dict[str, ForwardMigration],
) -> set[str]:
    _verify_applied_forward(conn, applied, markers)
    squash = reset_history_names(applied - markers.keys(), required)
    dependencies = {dep for name in applied & markers.keys() for dep in markers[name].dependencies}
    if blocked := dependencies & squash:
        raise MigrationHistoryGap(f"Reset would delete forward dependencies {sorted(blocked)}")
    return squash


def _apply_migration(
    conn: psycopg.Connection,
    name: str,
    path: Path,
    squash: set[str],
    *,
    proof: str | None = None,
    already_stamped: bool = False,
) -> None:
    content = path.read_bytes()
    if proof is not None and sha256(content).hexdigest() != proof:
        raise MigrationLayoutError(f"{name}: SQL digest differs from its rollback-safety proof")
    body = content.decode()
    logger.info("[migration] {name} applying...", name=name)
    try:
        with conn.transaction(), conn.cursor() as cur:
            # A tracked SQL file may carry multiple statements. Use the simple
            # protocol even on connections configured to prepare the first call.
            cur.execute(body, prepare=False)  # type: ignore[arg-type]
            if proof is not None:
                cur.execute(
                    "INSERT INTO schema_migrations (name, rollback_safe) VALUES (%s, true)",
                    (name,),
                )
            elif not already_stamped:
                cur.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (name,))
            if squash:
                # The anchor and deletion must commit together.
                _squash_reset_history(conn, squash)
    except psycopg.Error as exc:
        raise MigrationFailed(f"apply migration {name} failed: {exc}") from exc
    logger.info("[migration] {name} applied", name=name)


def _verify_applied_forward(
    conn: psycopg.Connection, applied: set[str], markers: dict[str, ForwardMigration]
) -> None:
    for name in sorted(applied & markers.keys()):
        marker = markers[name]
        require_dependencies(marker, applied)
        verify_forward_contract(conn, marker)


def check_forward_schema(
    conn: psycopg.Connection,
    marker: ForwardMigration,
    *,
    migrations_dir: Path,
    manifest: tuple[ForwardMigration, ...] = FORWARD_MIGRATIONS,
) -> set[str]:
    check_schema_version(conn, migrations_dir=migrations_dir, manifest=manifest)
    applied = applied_migration_names(conn)
    require_dependencies(marker, applied)
    return applied


def apply_forward_migration(
    conn: psycopg.Connection,
    *,
    name: str,
    machine_name: Callable[[], str],
    migrations_dir: Path,
    home: Path,
    authority: OwnerAuthority,
    require_fleet: Callable[[ForwardMigration], tuple[int, int]],
    pooler_clients: Callable[[], Iterable[tuple[str, str]]],
    manifest: tuple[ForwardMigration, ...] = FORWARD_MIGRATIONS,
    max_unnamed_attempts: int = DEFAULT_MAX_UNNAMED_ATTEMPTS,
    unnamed_retry_delay_s: float = DEFAULT_UNNAMED_RETRY_DELAY_S,
    sleep: Callable[[float], None] = retry_sleep,
) -> None:
    """Run one explicit expand step on the direct, idle owner connection."""
    authority.require_forward_session(conn)
    markers = forward_by_name(manifest)
    marker = markers.get(name)
    if marker is None:
        raise MigrationLayoutError(f"No reviewed forward migration named {name}")
    if marker.compatible_release is None:
        raise MigrationLayoutError(f"No compatible release pinned for {name}")
    with schema_mutation_lock(conn):
        _assert_migration_authority(
            conn, machine_name=machine_name, migrations_dir=migrations_dir, home=home
        )
        applied = check_forward_schema(
            conn, marker, migrations_dir=migrations_dir, manifest=manifest
        )
        if name in applied:
            return
        paths = dict(list_migration_files(migrations_dir=migrations_dir))
        path = paths.get(name)
        if path is None:
            raise MigrationLayoutError(f"No tracked SQL for forward migration {name}")
        observed, target = require_fleet(marker)
        minimum = raise_minimum(conn, observed=observed, minimum=target)
        require_drained_writers(
            conn,
            minimum=minimum,
            pooler_clients=pooler_clients,
            max_unnamed_attempts=max_unnamed_attempts,
            unnamed_retry_delay_s=unnamed_retry_delay_s,
            sleep=sleep,
        )
        followups = [
            ordinary
            for ordinary, dependency in _ORDINARY_EXPANSION_DEPENDENCIES.items()
            if dependency == name
            and ordinary in paths
            and (ordinary not in applied or ordinary == _RUNTIME_EVENT_TIMESTAMPS)
        ]
        if not followups:
            apply_forward_sql(conn, marker, path)
            return
        with conn.transaction():
            apply_forward_sql(conn, marker, path)
            for ordinary in followups:
                _apply_migration(
                    conn, ordinary, paths[ordinary], set(), already_stamped=ordinary in applied
                )
