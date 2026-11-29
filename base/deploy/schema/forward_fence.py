# meiva:link base/deploy/schema/docs/migrations.md

from collections.abc import Iterable
from dataclasses import dataclass

import psycopg
from psycopg.rows import tuple_row

from base.cluster.authority import MONITOR_ROLE
from base.db.code_version_gate import application_code_version
from base.db.rows import query_all
from base.deploy.schema.migration_errors import MigrationError


@dataclass(frozen=True)
class _PreparedTransaction:
    gid: str


def raise_minimum(conn: psycopg.Connection, *, observed: int, minimum: int) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        row = cur.execute(
            "UPDATE public.deployment_state "
            "SET min_code_version = GREATEST(min_code_version, %s) "
            "WHERE id = 1 AND min_code_version = %s "
            "RETURNING min_code_version",
            (minimum, observed),
        ).fetchone()
    if row is None or not isinstance(row[0], int) or row[0] < 1:
        raise MigrationError(f"Deployment floor changed or is missing after observing {observed}")
    return row[0]


def require_drained_writers(
    conn: psycopg.Connection, *, minimum: int, pooler_clients: Iterable[tuple[str, str]]
) -> None:
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cur:
        _ = cur.execute("SET LOCAL ROLE NONE")
        observed = cur.execute(
            "SELECT application_name, format('backend %%s role %%s (%%s)', pid, usename, state) "
            "FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND backend_type NOT IN ('autovacuum worker', 'parallel worker') "
            "AND (usename IS DISTINCT FROM %s "
            "OR has_table_privilege(usesysid, 'public.schema_migrations', 'INSERT,UPDATE,DELETE') "
            "OR pg_has_role(usesysid, (SELECT datdba FROM pg_database "
            "WHERE datname = current_database()), 'MEMBER'))",
            (MONITOR_ROLE,),
        ).fetchall()
        prepared = query_all(
            conn,
            _PreparedTransaction,
            "SELECT gid FROM pg_prepared_xacts WHERE database = current_database()",
        )
    blocked = [
        f"{identity} app={application!r}"
        for application, identity in (*observed, *pooler_clients)
        if (application_code_version(application) or 0) < minimum
    ]
    blocked.extend(f"prepared transaction {txn.gid!r}" for txn in prepared)
    if blocked:
        raise MigrationError(
            f"Drain stale or unverified database writers at floor {minimum}: "
            + ", ".join(sorted(blocked))
        )
