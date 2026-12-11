# meiva:link agent/ownership/README.md

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncClientCursor, AsyncConnection, Connection, sql
from psycopg.rows import DictRow, TupleRow, class_row

from base.db.code_version_gate import APPLICATION_LOCK_LABEL_SQL
from base.db.pooled_session import PG_WORK_TRANSACTION_SQL
from base.db.protocols import AsyncConnectionLike
from base.deploy.schema.forward_markers import RUNTIME_WRITE_LEASE_MARKER
from base.native_process.runtime_incarnation import (
    HOSTED_WRITE_ACTIVATION_VERSION,
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)


@dataclass(frozen=True)
class LockedOwner:
    status: str
    machine: str
    harness: str
    session_index: int
    generation: UUID | None
    owner: UUID | None
    lease_id: UUID | None
    activation_version: int | None

    @property
    def requires_lease(self) -> bool:
        return self.activation_version is not None or self.lease_id is not None


type WriteConnection = AsyncConnectionLike | AsyncConnection[DictRow]

_OWNER_QUERY: LiteralString = (
    "SELECT m.status, m.machine, m.harness, m.session_index, "
    "m.runtime_generation AS generation, m.runtime_owner AS owner, "
)
_OWNER_ACTIVE: LiteralString = (
    "m.write_lease_id AS lease_id, m.runtime_activation_version AS activation_version "
)
_OWNER_COMPATIBLE: LiteralString = (
    "(to_jsonb(m)->>'write_lease_id')::uuid AS lease_id, "
    "(to_jsonb(m)->>'runtime_activation_version')::int AS activation_version "
)
# meiva:link base/db/docs/code-version-gate.md
AGENT_LOCK_TARGET: LiteralString = (
    f"(SELECT %s::bigint WHERE {APPLICATION_LOCK_LABEL_SQL} IS NOT NULL)"
)
_OWNER_KEY: LiteralString = f"FROM agents_meta m WHERE m.id = {AGENT_LOCK_TARGET} FOR UPDATE"


def owner_lock_label(agent_id: int, *, stacklevel: int = 1) -> str:
    name = (
        sys._getframe(stacklevel).f_code.co_name.encode("ascii", errors="replace").decode("ascii")
    )
    return f"{agent_id}:{name}"


async def lock_owner(
    conn: WriteConnection, agent_id: int, *, expects_lease: bool = False, stacklevel: int = 1
) -> LockedOwner | None:
    field = _OWNER_ACTIVE if expects_lease else _OWNER_COMPATIBLE
    label = owner_lock_label(agent_id, stacklevel=stacklevel + 1)
    async with conn.cursor(row_factory=class_row(LockedOwner)) as cur:
        _ = await cur.execute(_OWNER_QUERY + field + _OWNER_KEY, (agent_id, label))
        return await cur.fetchone()


async def lease_schema_applied(conn: AsyncConnectionLike) -> bool:
    async with conn.cursor() as cur:
        _ = await cur.execute(
            "SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = %s)",
            (RUNTIME_WRITE_LEASE_MARKER,),
        )
        return await cur.fetchone() == (True,)


@dataclass(frozen=True)
class _Route:
    seq: int
    session_id: str | None


_ROUTE_SQL: LiteralString = (
    "SELECT seq, session_id FROM agent_harness_epochs "
    "WHERE agent_id = %s AND ended_at IS NULL FOR SHARE"
)


def _routed_lease(
    row: LockedOwner, route: _Route | None, lease_id: UUID, activation_version: int
) -> RuntimeWriteLease:
    return RuntimeWriteLease(
        lease_id,
        row.machine,
        row.harness,
        route.seq if route is not None else None,
        route.session_id if route is not None else None,
        activation_version,
    )


async def read_write_lease(
    conn: WriteConnection, agent_id: int, row: LockedOwner, lease_id: UUID, activation_version: int
) -> RuntimeWriteLease:
    async with conn.cursor(row_factory=class_row(_Route)) as cur:
        _ = await cur.execute(_ROUTE_SQL, (agent_id,))
        route = await cur.fetchone()
    return _routed_lease(row, route, lease_id, activation_version)


def _matches_owner(incarnation: RuntimeIncarnation, row: LockedOwner) -> bool:
    if (
        row.status not in ("running", "idling")
        or row.owner != incarnation.owner
        or row.generation != incarnation.generation
    ):
        return False
    lease = incarnation.write_lease
    if lease is None:
        return not row.requires_lease
    return row.lease_id == lease.id and row.activation_version == HOSTED_WRITE_ACTIVATION_VERSION


async def matches_runtime_writer(
    conn: WriteConnection, incarnation: RuntimeIncarnation, row: LockedOwner
) -> bool:
    if not _matches_owner(incarnation, row):
        return False
    lease = incarnation.write_lease
    return (
        lease is None
        or await read_write_lease(
            conn, incarnation.agent_id, row, lease.id, HOSTED_WRITE_ACTIVATION_VERSION
        )
        == lease
    )


def runtime_write_is_current_sync(conn: Connection, incarnation: RuntimeIncarnation) -> bool:
    lease = incarnation.write_lease
    field = _OWNER_COMPATIBLE if lease is None else _OWNER_ACTIVE
    label = owner_lock_label(incarnation.agent_id, stacklevel=2)
    with conn.cursor(row_factory=class_row(LockedOwner)) as cur:
        _ = cur.execute(_OWNER_QUERY + field + _OWNER_KEY, (incarnation.agent_id, label))
        row = cur.fetchone()
    if row is None or not _matches_owner(incarnation, row):
        return False
    if lease is None:
        return True
    with conn.cursor(row_factory=class_row(_Route)) as cur:
        _ = cur.execute(_ROUTE_SQL, (incarnation.agent_id,))
        route = cur.fetchone()
    return _routed_lease(row, route, lease.id, HOSTED_WRITE_ACTIVATION_VERSION) == lease


async def lock_runtime_writer(
    conn: WriteConnection, incarnation: RuntimeIncarnation, *, stacklevel: int = 1
) -> LockedOwner:
    row = await lock_owner(
        conn,
        incarnation.agent_id,
        expects_lease=incarnation.write_lease is not None,
        stacklevel=stacklevel + 1,
    )
    if row is not None and await matches_runtime_writer(conn, incarnation, row):
        return row
    raise StaleIncarnationError(f"stale runtime write for agent {incarnation.agent_id}")


_OWNER_RESULT_OFFSET = 1 + len(PG_WORK_TRANSACTION_SQL.split("; "))


async def begin_locked_runtime_write(
    conn: AsyncConnection[TupleRow],
    incarnation: RuntimeIncarnation,
    *,
    lock_timeout: str | None = None,
) -> LockedOwner:
    lease = incarnation.write_lease
    if lease is None:
        raise ValueError("a batched runtime write requires an admitted write lease")
    label = owner_lock_label(incarnation.agent_id, stacklevel=2)
    timeout_sql = (
        "; SELECT set_config('lock_timeout', %s, true)" if lock_timeout is not None else ""
    )
    timeout_params = (lock_timeout,) if lock_timeout is not None else ()
    async with AsyncClientCursor[LockedOwner | _Route](
        conn, row_factory=class_row(LockedOwner)
    ) as cur:
        _ = await cur.execute(
            "BEGIN READ WRITE; "
            + PG_WORK_TRANSACTION_SQL
            + timeout_sql
            + "; "
            + _OWNER_QUERY
            + _OWNER_ACTIVE
            + _OWNER_KEY
            + "; "
            + _ROUTE_SQL,
            (*timeout_params, incarnation.agent_id, label, incarnation.agent_id),
        )
        for _ in range(_OWNER_RESULT_OFFSET + len(timeout_params)):
            if not cur.nextset():
                raise RuntimeError("runtime write batch did not return its owner")
        owner = await cur.fetchone()
        if not cur.nextset():
            raise RuntimeError("runtime write batch did not return its route")
        cur.row_factory = class_row(_Route)
        route = await cur.fetchone()
    if isinstance(owner, _Route) or isinstance(route, LockedOwner):
        raise TypeError("runtime write batch returned unexpected rows")
    if (
        owner is None
        or not _matches_owner(incarnation, owner)
        or _routed_lease(owner, route, lease.id, HOSTED_WRITE_ACTIVATION_VERSION) != lease
    ):
        raise StaleIncarnationError(f"stale runtime write for agent {incarnation.agent_id}")
    return owner


async def runtime_write_is_current(
    agent_id: int, incarnation: RuntimeIncarnation | None, conn: AsyncConnectionLike
) -> bool:
    if incarnation is None:
        row = await lock_owner(conn, agent_id, stacklevel=2)
        return row is None or (not row.requires_lease and row.status != "held")
    _ = incarnation.require_agent(agent_id)
    row = await lock_owner(
        conn, agent_id, expects_lease=incarnation.write_lease is not None, stacklevel=2
    )
    return row is not None and await matches_runtime_writer(conn, incarnation, row)


def runtime_writer_condition(
    incarnation: RuntimeIncarnation | None, *, nowait: bool = False
) -> tuple[sql.Composable, dict[str, object]]:
    unleased = sql.SQL(
        "to_jsonb(m)->>'write_lease_id' IS NULL "
        "AND to_jsonb(m)->>'runtime_activation_version' IS NULL"
    )
    if incarnation is None:
        return sql.SQL("m.status <> 'held' AND ") + unleased, {}
    owner = sql.SQL(
        "m.status IN ('running','idling') AND m.runtime_owner = %(owner)s "
        "AND m.runtime_generation = %(generation)s"
    )
    params: dict[str, object] = {"owner": incarnation.owner, "generation": incarnation.generation}
    lease = incarnation.write_lease
    if lease is None:
        return owner + sql.SQL(" AND ") + unleased, params
    if lease.activation_version != HOSTED_WRITE_ACTIVATION_VERSION:
        return sql.SQL("FALSE"), {}
    params.update(
        machine=lease.machine,
        harness=lease.harness,
        lease=lease.id,
        activation=lease.activation_version,
        epoch=lease.epoch,
        session=lease.session_id,
    )
    return owner + sql.SQL(
        " AND m.machine = %(machine)s AND m.harness = %(harness)s"
        " AND m.write_lease_id = %(lease)s AND m.runtime_activation_version = %(activation)s"
        " AND COALESCE((SELECT e.seq IS NOT DISTINCT FROM %(epoch)s::int"
        " AND e.session_id IS NOT DISTINCT FROM %(session)s::text "
        "FROM agent_harness_epochs e WHERE e.agent_id=m.id AND e.ended_at IS NULL FOR SHARE{}), "
        "%(epoch)s::int IS NULL AND %(session)s::text IS NULL)"
    ).format(sql.SQL(" NOWAIT") if nowait else sql.SQL("")), params


async def execute_runtime_owner_batch(
    conn: AsyncConnection[TupleRow],
    agent_id: int,
    write: sql.Composable,
    params: Mapping[str, object] | None = None,
    *,
    lock_timeout: str | None = None,
    nowait: bool = False,
) -> list[TupleRow]:
    if not conn.autocommit:
        raise ValueError("a runtime owner batch must own its transaction")
    label = owner_lock_label(agent_id, stacklevel=2)
    target = sql.SQL(AGENT_LOCK_TARGET.replace("%s", "{}")).format(
        sql.Literal(agent_id), sql.Literal(label)
    )
    settings = sql.SQL("BEGIN READ WRITE; {}; ").format(sql.SQL(PG_WORK_TRANSACTION_SQL))
    if lock_timeout is not None:
        settings += sql.SQL("SELECT set_config('lock_timeout', {}, true); ").format(
            sql.Literal(lock_timeout)
        )
    lock = sql.SQL("SELECT m.id FROM agents_meta m WHERE m.id={} FOR UPDATE{}; ").format(
        target, sql.SQL(" NOWAIT") if nowait else sql.SQL("")
    )
    rows: list[TupleRow] = []
    async with AsyncClientCursor(conn) as cur:
        _ = await cur.execute(settings + lock + write + sql.SQL("; COMMIT"), params)
        while cur.nextset():
            if cur.description is not None:
                rows = await cur.fetchall()
    return rows
