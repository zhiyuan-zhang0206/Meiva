# meiva:link agent/preparation/external/README.md

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from base.agents.context import MeivaContext
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.messages.harness_input_key import recorded_input_key
from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.db.protocols import AsyncConnectionLike
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import EXTERNAL_PREPARATION_MARKER
from base.host.atomic_io import write_bytes_atomic
from base.paths import external_preparation_journal_dir

from .model import Attempt, State, UnresolvedInput

_STATE = TypeAdapter(State)
_ATTEMPT = TypeAdapter(Attempt)


class Store:
    def __init__(
        self,
        conn: AsyncConnectionLike | None,
        *,
        agent_id: int,
        epoch: int,
        postgres: bool,
        local: Path,
    ) -> None:
        self.conn = conn
        self.agent_id = agent_id
        self.epoch = epoch
        self.postgres = postgres
        self.local = local / str(agent_id) / str(epoch)

    def _path(self, key: str, *, epoch: int | None = None) -> Path:
        root = self.local if epoch is None else self.local.parent / str(epoch)
        return root / (sha256(key.encode()).hexdigest() + ".json")

    def _read_local[T](
        self, key: str, codec: TypeAdapter[T], *, epoch: int | None = None
    ) -> T | None:
        try:
            content = self._path(key, epoch=epoch).read_bytes()
        except FileNotFoundError:
            return None
        return codec.validate_json(content)

    async def _read[T](self, key: str, codec: TypeAdapter[T]) -> T | None:
        if self.postgres:
            if self.conn is None:
                raise RuntimeError("External preparation store requires a transaction")
            cur = await self.conn.execute(
                "SELECT document FROM runtime_external_preparation "
                "WHERE agent_id = %s AND epoch = %s AND record_key = %s",
                (self.agent_id, self.epoch, key),
            )
            row = await cur.fetchone()
            if row is not None:
                return codec.validate_python(row[0])
        return self._read_local(key, codec)

    async def _write[T](self, key: str, value: T, codec: TypeAdapter[T]) -> None:
        if self.postgres:
            if self.conn is None:
                raise RuntimeError("External preparation store requires a transaction")
            _ = await self.conn.execute(
                "INSERT INTO runtime_external_preparation (agent_id, epoch, record_key, document) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (agent_id, epoch, record_key) "
                "DO UPDATE SET document = EXCLUDED.document",
                (
                    self.agent_id,
                    self.epoch,
                    key,
                    Jsonb(codec.dump_python(value, mode="json")),
                ),
            )
        else:
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(path, codec.dump_json(value), mode=0o600, sync_parent=True)

    async def state(self) -> State:
        return await self._read("state", _STATE) or State()

    async def write_state(self, state: State) -> None:
        await self._write("state", state, _STATE)

    async def birth_recorded(self) -> bool:
        if self.epoch != 0:
            return False
        if self.conn is None:
            return True
        cur = await self.conn.execute(
            "SELECT m.birth_config -> %s::text = to_jsonb(%s::integer) "
            "AND (birth.harness IS NULL OR birth.harness = m.harness) "
            "FROM agents_meta m LEFT JOIN agent_harness_epochs birth "
            "ON birth.agent_id=m.id AND birth.seq=0 WHERE m.id=%s",
            (
                EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
                EXTERNAL_PREPARATION_BIRTH_VERSION,
                self.agent_id,
            ),
        )
        return await cur.fetchone() == (True,)

    async def first_provider_epoch(self, harness: str) -> bool:
        if self.conn is None or self.epoch == 0:
            return False
        cur = await self.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM agent_harness_epochs active "
            "JOIN agent_harness_epochs birth ON birth.agent_id=active.agent_id "
            "AND birth.seq=0 AND birth.switched_by='birth' "
            "WHERE active.agent_id=%s AND active.seq=%s AND active.harness=%s "
            "AND active.ended_at IS NULL AND active.switched_by IN ('self','user','operator') "
            "AND active.session_id IS NULL AND active.source_start IS NULL "
            "AND active.seq=(SELECT count(*) FROM agent_harness_epochs known "
            "WHERE known.agent_id=active.agent_id AND known.seq<active.seq) "
            "AND NOT EXISTS (SELECT 1 FROM agent_harness_epochs previous "
            "WHERE previous.agent_id=active.agent_id AND previous.seq<active.seq "
            "AND previous.harness=active.harness))",
            (self.agent_id, self.epoch, harness),
        )
        return await cur.fetchone() == (True,)

    async def unresolved_attempts(self) -> tuple[UnresolvedInput, ...]:
        if self.conn is None:
            return ()
        cur = await self.conn.execute(
            "SELECT id, payload, claimed_at FROM inbound_messages "
            "WHERE agent_id=%s AND status='claimed' ORDER BY id",
            (self.agent_id,),
        )
        rows = TypeAdapter(tuple[tuple[int, dict[str, object] | None, datetime | None], ...])
        return tuple(
            UnresolvedInput(row, recorded_input_key(row, payload), claimed_at)
            for row, payload, claimed_at in rows.validate_python(await cur.fetchall())
        )

    async def _prior_epoch_states(self) -> tuple[tuple[int, bool, State | None], ...]:
        if self.conn is None or not self.epoch:
            return ()
        if self.postgres:
            cur = await self.conn.execute(
                "SELECT previous.seq, "
                "previous.harness = current.harness "
                "AND current.session_id IS NOT NULL "
                "AND previous.session_id IS NOT DISTINCT FROM current.session_id, "
                "prep.document "
                "FROM agent_harness_epochs current "
                "JOIN agent_harness_epochs previous "
                "ON current.agent_id = previous.agent_id "
                "LEFT JOIN runtime_external_preparation prep "
                "ON prep.agent_id = previous.agent_id "
                "AND prep.epoch = previous.seq "
                "AND prep.record_key = 'state' "
                "WHERE current.agent_id=%s AND current.seq=%s AND previous.seq < current.seq "
                "ORDER BY previous.seq DESC",
                (self.agent_id, self.epoch),
            )
            pg_rows = TypeAdapter(
                tuple[tuple[int, bool, dict[str, object] | None], ...]
            ).validate_python(await cur.fetchall())
            return tuple(
                (
                    epoch,
                    same_session,
                    _STATE.validate_python(document)
                    if document is not None
                    else self._read_local("state", _STATE, epoch=epoch),
                )
                for epoch, same_session, document in pg_rows
            )
        cur = await self.conn.execute(
            "SELECT previous.seq, "
            "previous.harness = current.harness "
            "AND current.session_id IS NOT NULL "
            "AND previous.session_id IS NOT DISTINCT FROM current.session_id "
            "FROM agent_harness_epochs current "
            "JOIN agent_harness_epochs previous "
            "ON current.agent_id = previous.agent_id "
            "WHERE current.agent_id=%s AND current.seq=%s AND previous.seq < current.seq "
            "ORDER BY previous.seq DESC",
            (self.agent_id, self.epoch),
        )
        epoch_rows = TypeAdapter(tuple[tuple[int, bool], ...]).validate_python(await cur.fetchall())
        return tuple(
            (epoch, same_session, self._read_local("state", _STATE, epoch=epoch))
            for epoch, same_session in epoch_rows
        )

    async def previous_state(self) -> tuple[int, State] | None:
        latest_activated: int | None = None
        for epoch, same_session, state in await self._prior_epoch_states():
            if state is None or state.activation is None:
                continue
            if same_session:
                return epoch, state
            if latest_activated is None:
                latest_activated = epoch
        if latest_activated is not None:
            return latest_activated, State()
        return None

    async def attempt(self, attempt_id: str) -> Attempt | None:
        return await self._read("attempt:" + attempt_id, _ATTEMPT)

    async def write_attempt(self, attempt_id: str, attempt: Attempt) -> None:
        await self._write("attempt:" + attempt_id, attempt, _ATTEMPT)


async def _store(ctx: MeivaContext, agent_id: int, conn: AsyncConnectionLike | None) -> Store:
    local = external_preparation_journal_dir(home=ctx.require_meiva_home())
    if conn is None:
        return Store(conn, agent_id=agent_id, epoch=0, postgres=False, local=local)
    incarnation = ctx.original_incarnation
    if incarnation is None:
        raise ValueError("External preparation requires the admitted runtime incarnation")
    _ = await lock_runtime_writer(conn, incarnation.require_agent(agent_id))
    epoch, postgres = await active_preparation_epoch(conn, agent_id)
    return Store(conn, agent_id=agent_id, epoch=epoch, postgres=postgres, local=local)


async def active_preparation_epoch(conn: AsyncConnectionLike, agent_id: int) -> tuple[int, bool]:
    cursor = await conn.execute(
        "SELECT (SELECT seq FROM agent_harness_epochs WHERE agent_id = %s AND ended_at IS NULL), "
        "EXISTS (SELECT 1 FROM schema_migrations WHERE name = %s)",
        (agent_id, EXTERNAL_PREPARATION_MARKER),
    )
    match await cursor.fetchone():
        case (None | int() as epoch, bool() as postgres):
            return epoch or 0, postgres
        case _:
            raise RuntimeError("could not read External preparation schema and epoch")


@asynccontextmanager
async def preparation_transaction(
    ctx: MeivaContext, agent_id: int, connection: AsyncConnectionLike | None = None
) -> AsyncGenerator[Store]:
    if connection is not None or ctx.ops_pool is None:
        yield await _store(ctx, agent_id, connection)
    else:
        async with async_write_transaction(ctx.ops_pool) as conn:
            yield await _store(ctx, agent_id, conn)
