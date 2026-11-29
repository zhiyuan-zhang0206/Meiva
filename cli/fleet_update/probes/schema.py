# meiva:link cli/fleet_update/docs/structure.md

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

from base.cluster import assert_checkpoint_dependency_pinned
from base.cluster.checkpoint_schema import PostgresCheckpointSchema
from base.cluster.dataplane.provision_plan import (
    CheckpointSchemaError,
    expected_checkpoint_schema_versions,
    verify_checkpoint_schema_versions,
)
from base.cluster.provision import CHECKPOINT_SCHEMA_MEIVA_MIGRATIONS, checkpoint_schema_versions
from base.db import connect_url
from base.db.code_version_gate import read_minimum_code_version
from base.deploy.schema.migrations import (
    BASELINE_NAME,
    MIGRATION_LOCK_KEY,
    schema_migration_sets,
)
from base.host.net.url_secret import url_with_query_param


def schema_snapshot(url: str, migrations: Path) -> tuple[set[str], set[str], int]:
    with connect_url(url, autocommit=True) as connection, connection.transaction():
        _ = connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        required, applied = schema_migration_sets(connection, migrations_dir=migrations)
        return required, applied, read_minimum_code_version(connection)


def schema_version(names: set[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(names)).encode()).hexdigest()


def schema_status(required: set[str], applied: set[str], *, allow_pending: bool) -> str:
    if extra := applied - required:
        return f"schema ahead of target, unknown applied migrations {sorted(extra)}"
    if BASELINE_NAME not in applied:
        return "schema omits the target baseline"
    if missing := required - applied:
        if not allow_pending:
            return f"schema behind target, missing migrations {sorted(missing)}"
        return "migration-pending"
    return "ready"


def checkpoint_status(url: str, required: set[str], *, pending: set[str]) -> str:
    manifest = CHECKPOINT_SCHEMA_MEIVA_MIGRATIONS
    upstream = PostgresCheckpointSchema().migrations
    try:
        assert_checkpoint_dependency_pinned(
            required, manifest=manifest, upstream_migrations=upstream
        )
        expected = expected_checkpoint_schema_versions(upstream, manifest)
        applied = checkpoint_schema_versions(url)
        if applied is not None and applied != expected:
            anticipated = {version for version, name in manifest.items() if name in pending}
            verify_checkpoint_schema_versions(applied | anticipated, expected)
            return "migration-pending"
        verify_checkpoint_schema_versions(applied, expected)
    except CheckpointSchemaError as exc:
        return str(exc)
    return "ready"


def guard_stop(url: str, *, version: int, hold: Callable[[Callable[[], int]], None]) -> None:
    tagged = url_with_query_param(url, "application_name", f"meiva:fleet-stop:v{version}")
    with connect_url(tagged, autocommit=True) as conn, conn.transaction():
        acquired = conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
        if acquired.fetchone() != (True,):
            raise RuntimeError("schema mutation already holds stop admission")

        def minimum() -> int:
            floor = read_minimum_code_version(conn)
            if version < floor:
                raise RuntimeError(f"target version {version} is below database minimum {floor}")
            return floor

        hold(minimum)
