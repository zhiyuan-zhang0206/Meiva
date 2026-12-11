# meiva:link agent/preparation/external/README.md

import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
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
from base.native_process.runtime_incarnation import StaleIncarnationError
from base.paths import external_preparation_journal_dir

from .model import Attempt, State, UnresolvedInput

_STATE = TypeAdapter(State)
_ATTEMPT = TypeAdapter(Attempt)


def _journal_path(root: Path, epoch: int, key: str) -> Path:
    return root / str(epoch) / (sha256(key.encode()).hexdigest() + ".json")


type JournalReader = Callable[[Path], bytes | None]
type JournalStamp = tuple[int, int, int, int, int]


def _journal_stamp(path: Path) -> JournalStamp | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@dataclass(frozen=True)
class _JournalDocument:
    stamp: JournalStamp | None
    content: bytes | OSError | StaleIncarnationError | None


def _sample_document(path: Path, read: JournalReader) -> _JournalDocument:
    stamp = None
    try:
        stamp = _journal_stamp(path)
        content = read(path)
        current = _journal_stamp(path)
    except OSError as exc:
        return _JournalDocument(stamp, exc)
    if current != stamp or (content is None) != (stamp is None):
        return _JournalDocument(
            stamp, StaleIncarnationError("external preparation journal changed while sampling")
        )
    return _JournalDocument(stamp, content)


def _journal_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


@dataclass
class PreparationJournal:
    root: Path
    agent_id: int
    epoch: int
    documents: dict[tuple[int, str], _JournalDocument]

    def read[T](self, epoch: int, key: str, codec: TypeAdapter[T]) -> T | None:
        entry = (epoch, key)
        document = self.documents[entry] if epoch == self.epoch else self.documents.get(entry)
        path = _journal_path(self.root, epoch, key)
        if _journal_stamp(path) != (document.stamp if document is not None else None):
            raise StaleIncarnationError(
                f"external preparation journal changed for agent {self.agent_id}"
            )
        content = document.content if document is not None else None
        if isinstance(content, (OSError, StaleIncarnationError)):
            raise content
        return None if content is None else codec.validate_json(content)

    def write(self, key: str, content: bytes) -> None:
        path = _journal_path(self.root, self.epoch, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(path, content, mode=0o600, sync_parent=True)
        self.documents[self.epoch, key] = _JournalDocument(_journal_stamp(path), content)


def _sample_journal(
    root: Path,
    agent_id: int,
    epoch: int,
    attempt_ids: Sequence[str],
    *,
    history: bool,
    read: JournalReader,
) -> PreparationJournal:
    root = root / str(agent_id)
    current_keys = ("state", *dict.fromkeys("attempt:" + key for key in attempt_ids))
    paths = {(epoch, key): _journal_path(root, epoch, key) for key in current_keys}
    if history and epoch > 0:
        for path in root.glob(f"*/{paths[epoch, 'state'].name}"):
            scope = path.parent.name
            if scope.isascii() and scope.isdecimal() and (prior := int(scope)) < epoch:
                paths[prior, "state"] = path
    documents = {key: _sample_document(path, read) for key, path in paths.items()}
    return PreparationJournal(root, agent_id, epoch, documents)


async def sample_preparation_journal(
    root: Path,
    agent_id: int,
    epoch: int,
    *,
    attempt_ids: Sequence[str] = (),
    history: bool = False,
    read: JournalReader = _journal_bytes,
) -> PreparationJournal:
    return await asyncio.to_thread(
        _sample_journal, root, agent_id, epoch, attempt_ids, history=history, read=read
    )


class Store:
    def __init__(
        self,
        conn: AsyncConnectionLike | None,
        *,
        postgres: bool,
        journal: PreparationJournal,
    ) -> None:
        self.conn = conn
        self.agent_id = journal.agent_id
        self.epoch = journal.epoch
        self.postgres = postgres
        self.journal = journal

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
        return self.journal.read(self.epoch, key, codec)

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
            self.journal.write(key, codec.dump_json(value))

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
                    else self.journal.read(epoch, "state", _STATE),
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
            (epoch, same_session, self.journal.read(epoch, "state", _STATE))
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


async def preparation_store(
    ctx: MeivaContext, journal: PreparationJournal, conn: AsyncConnectionLike | None
) -> Store:
    if conn is None:
        return Store(None, postgres=False, journal=journal)
    agent_id = journal.agent_id
    incarnation = ctx.original_incarnation
    if incarnation is None:
        raise ValueError("External preparation requires the admitted runtime incarnation")
    _ = await lock_runtime_writer(conn, incarnation.require_agent(agent_id))
    epoch, postgres = await active_preparation_epoch(conn, agent_id)
    if epoch != journal.epoch:
        raise StaleIncarnationError(f"preparation journal epoch changed for agent {agent_id}")
    return Store(conn, postgres=postgres, journal=journal)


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


async def _journal_epoch(ctx: MeivaContext, agent_id: int) -> int:
    if (pool := ctx.ops_pool) is None:
        return 0
    owner = ctx.require_original_incarnation(agent_id)
    if owner.write_lease is not None:
        return owner.write_lease.epoch or 0
    async with pool.connection() as conn:
        epoch, _ = await active_preparation_epoch(conn, agent_id)
    return epoch


@asynccontextmanager
async def preparation_journal(
    ctx: MeivaContext,
    agent_id: int,
    *,
    attempt_ids: Sequence[str] = (),
    history: bool = False,
    read: JournalReader = _journal_bytes,
) -> AsyncGenerator[PreparationJournal]:
    # meiva:link agent/preparation/external/README.md
    root = external_preparation_journal_dir(home=ctx.require_meiva_home())
    async with ctx.preparation_journal_lock:
        epoch = await _journal_epoch(ctx, agent_id)
        yield await sample_preparation_journal(
            root, agent_id, epoch, attempt_ids=attempt_ids, history=history, read=read
        )


@asynccontextmanager
async def preparation_transaction(
    ctx: MeivaContext,
    agent_id: int,
    *,
    attempt_ids: Sequence[str] = (),
    history: bool = False,
    read_journal: JournalReader = _journal_bytes,
) -> AsyncGenerator[Store]:
    async with preparation_journal(
        ctx, agent_id, attempt_ids=attempt_ids, history=history, read=read_journal
    ) as journal:
        if ctx.ops_pool is None:
            yield await preparation_store(ctx, journal, None)
        else:
            async with async_write_transaction(ctx.ops_pool) as conn:
                yield await preparation_store(ctx, journal, conn)
