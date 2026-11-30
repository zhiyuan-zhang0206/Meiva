# meiva:link agent/preparation/external/README.md

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from base.agents.context import MeivaContext
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.db.protocols import AsyncConnectionLike
from base.db.transaction import async_write_transaction
from base.deploy.schema.forward_markers import EXTERNAL_PREPARATION_MARKER
from base.host.atomic_io import write_bytes_atomic
from base.paths import harness_sessions_dir

from .model import Attempt, State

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

    def _path(self, key: str) -> Path:
        return self.local / (sha256(key.encode()).hexdigest() + ".json")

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
        try:
            content = self._path(key).read_bytes()
        except FileNotFoundError:
            return None
        return codec.validate_json(content)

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

    async def attempt(self, attempt_id: str) -> Attempt | None:
        return await self._read("attempt:" + attempt_id, _ATTEMPT)

    async def write_attempt(self, attempt_id: str, attempt: Attempt) -> None:
        await self._write("attempt:" + attempt_id, attempt, _ATTEMPT)


async def _store(ctx: MeivaContext, agent_id: int, conn: AsyncConnectionLike | None) -> Store:
    local = harness_sessions_dir(home=ctx.require_meiva_home()) / "preparation-v1"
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
