# meiva:note
# checkpoint-postgres 3.1.3 derives the walk cursor from the target itself (langgraph#8556), so only the message-reset suffix reader stays Meiva-owned; delete it once upstream stops body transfer at a reset.
# meiva:link base/agents/history/docs/checkpoint-replay.md

from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from inspect import signature
from typing import LiteralString

from langchain_core.messages import RemoveMessage, convert_to_messages
from langchain_core.runnables import RunnableConfig
from langgraph.channels.binop import _get_overwrite
from langgraph.checkpoint.base import DeltaChannelHistory, get_checkpoint_id, writes_sort_key
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.postgres.base import BasePostgresSaver, _DeltaStage2Row
from langgraph.checkpoint.serde.base import SerializerProtocol
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from psycopg import AsyncConnection, AsyncPipeline, Connection, Pipeline
from psycopg.rows import DictRow
from psycopg_pool import AsyncConnectionPool, ConnectionPool
from pydantic import TypeAdapter

from base.agents.messages.identity import held_value, message_group
from base.host.boundary.untyped import object_mapping, object_of
from base.log import logger

# an earlier task exception inventory: transport read guards, not conversation limits.
# A quarter-MiB batch bounds reset overfetch while reading the measured ~1-MiB
# active histories in a handful of requests. At most 128 usual UUID write keys
# keep the three composite-key request arrays around 12 KiB, including tiny
# or empty writes. One indivisible oversized value is fetched intact; neither
# guard truncates state or changes replay semantics, so these are not user knobs.
BODY_BATCH_BYTES = 256 * 1024
_BODY_BATCH_ROWS = 128

_ANCESTOR_COLUMNS = """
    c.checkpoint_id, c.parent_checkpoint_id,
    c.checkpoint -> 'channel_versions' ->> 'messages' AS ver_0,
    EXISTS (SELECT 1 FROM checkpoint_blobs b
            WHERE b.thread_id = c.thread_id AND b.checkpoint_ns = c.checkpoint_ns
              AND b.channel = 'messages'
              AND b.version = c.checkpoint -> 'channel_versions' ->> 'messages'
              AND b.type <> 'empty') AS hb_0,
    c.checkpoint -> 'channel_values' -> 'messages' AS inline_0
"""
_ANCESTORS_CTE = f"""
WITH RECURSIVE ancestors AS (
    SELECT {_ANCESTOR_COLUMNS}, 0 AS depth
    FROM checkpoints c
    WHERE c.thread_id = %s AND c.checkpoint_ns = %s AND c.checkpoint_id = %s
    UNION ALL
    SELECT {_ANCESTOR_COLUMNS}, a.depth + 1
    FROM ancestors a JOIN checkpoints c ON c.checkpoint_id = a.parent_checkpoint_id
    WHERE c.thread_id = %s AND c.checkpoint_ns = %s
      AND (a.depth = 0 OR NOT (a.hb_0 OR a.inline_0 IS NOT NULL))
      AND a.depth < COALESCE(%s::int, 2147483647)
)
"""  # noqa: S608 — only a static column list is interpolated
_ANCESTORS_SQL = _ANCESTORS_CTE + (
    "SELECT checkpoint_id, parent_checkpoint_id, ver_0, hb_0, inline_0, depth "
    "FROM ancestors ORDER BY depth"
)
_QUOTE_ANCESTORS_SQL = (
    _ANCESTORS_CTE  # noqa: S608 — static CTE and projection
    + """
SELECT checkpoint_id, parent_checkpoint_id, ver_0, hb_0, depth,
       CASE WHEN sum(inline_size) OVER (ORDER BY depth) <= %s THEN inline_0 END AS inline_0,
       inline_size
FROM (
    SELECT checkpoint_id, parent_checkpoint_id, ver_0, hb_0, depth, inline_0,
           coalesce(octet_length(inline_0::text), 0) AS inline_size
    FROM ancestors
) sized
ORDER BY depth
"""
)
_WRITE_KEYS_SQL = """
SELECT chain.depth, w.checkpoint_id, w.task_id, w.task_path, w.idx,
       octet_length(w.blob) AS size
FROM unnest(%s::text[]) WITH ORDINALITY AS chain(checkpoint_id, depth)
JOIN checkpoint_writes w USING (checkpoint_id)
WHERE w.thread_id = %s AND w.checkpoint_ns = %s AND w.channel = 'messages'
LIMIT %s
"""
_WRITE_BODIES_SQL = """
SELECT 'w'::text AS _kind, w.checkpoint_id, w.channel, w.type, w.blob,
       w.task_id, w.task_path, w.idx, NULL::text AS version
FROM unnest(%s::text[], %s::text[], %s::int[]) WITH ORDINALITY
     AS wanted(checkpoint_id, task_id, idx, ordinal)
JOIN checkpoint_writes w USING (checkpoint_id, task_id, idx)
WHERE w.thread_id = %s AND w.checkpoint_ns = %s AND w.channel = 'messages'
ORDER BY wanted.ordinal
"""
_SEED_SQL = """
SELECT 'b'::text AS _kind, NULL::text AS checkpoint_id, channel, type, blob,
       NULL::text AS task_id, NULL::text AS task_path, NULL::int AS idx, version
FROM checkpoint_blobs
WHERE thread_id = %s AND checkpoint_ns = %s AND channel = 'messages' AND version = %s
"""

_SEED_SIZE_SQL = """
SELECT octet_length(blob) AS size FROM checkpoint_blobs
WHERE thread_id = %s AND checkpoint_ns = %s AND channel = 'messages' AND version = %s
"""


class CheckpointQuoteBudgetError(ValueError):
    pass


@dataclass(slots=True)
class CheckpointQuoteBudget:
    bytes_left: int
    rows_left: int

    def take_bytes(self, size: int) -> None:
        if size > self.bytes_left:
            raise CheckpointQuoteBudgetError("The checkpoint quote exceeds its byte budget")
        self.bytes_left -= size

    def take_rows(self, count: int) -> None:
        if count > self.rows_left:
            raise CheckpointQuoteBudgetError("The checkpoint quote exceeds its replay row budget")
        self.rows_left -= count


_Query = tuple[LiteralString, Sequence[object]]
_Rows = list[DictRow]


# meiva:note
# One message write of the chain as `_WRITE_KEYS_SQL` lists it: where it sits in the chain
# (`depth`), its key in `checkpoint_writes` and the size of its blob.
@dataclass(frozen=True, slots=True)
class WriteKey:
    depth: int
    checkpoint_id: str
    task_id: str
    task_path: str
    idx: int
    size: int


_WRITE_KEYS = TypeAdapter(list[WriteKey])
_STAGE2_ROWS = TypeAdapter(list[_DeltaStage2Row])
_HISTORIES = TypeAdapter(dict[str, DeltaChannelHistory])


# meiva:note
# The connections the savers accept: a psycopg connection, or a pool that lends one per cursor.
# Those are the shapes `_internal.Conn` names upstream, stated from psycopg's own types.
SyncSaverConnection = Connection[DictRow] | ConnectionPool[Connection[DictRow]]
AsyncSaverConnection = AsyncConnection[DictRow] | AsyncConnectionPool[AsyncConnection[DictRow]]


# meiva:note
# What this adapter reads from checkpoint-postgres's private extension surface: the stage-2 row
# it builds, the key order it sorts one checkpoint's writes by, the overwrite detector it asks,
# and the three base-saver methods it drives. Upstream reshapes those inside a minor release --
# 3.1.3 itself changed the stage-2 row -- so a saver verifies the surface when it is built
# instead of meeting the change as a mis-cut message reset during a replay.
@dataclass(frozen=True, slots=True)
class PrivateSurface:
    stage2_row_fields: tuple[str, ...]
    writes_sort_key_parameters: tuple[str, ...]
    overwrite_reader_parameters: tuple[str, ...]
    ingest_page_parameters: tuple[str, ...]
    advance_walks_parameters: tuple[str, ...]
    build_history_keywords: tuple[str, ...]


_EXPECTED_STAGE2_FIELDS = (
    "_kind",
    "checkpoint_id",
    "channel",
    "type",
    "blob",
    "task_id",
    "task_path",
    "idx",
    "version",
)
_EXPECTED_WRITES_SORT_KEY = ("task_path", "task_id", "idx")
_EXPECTED_OVERWRITE_READER = ("value",)
_EXPECTED_INGEST_PAGE = (
    "stage1_rows",
    "channels",
    "parent_of",
    "ver_by_i_by_cid",
    "hb_by_i_by_cid",
    "inline_by_i_by_cid",
)
_EXPECTED_ADVANCE_WALKS = (
    "target_id",
    "channels",
    "parent_of",
    "ver_by_i_by_cid",
    "hb_by_i_by_cid",
    "inline_by_i_by_cid",
    "chain_by_ch",
    "seed_ver_by_ch",
    "seed_inline_by_ch",
    "walk_cursor_by_ch",
    "seeded",
)
_EXPECTED_BUILD_HISTORY = (
    "channels",
    "chain_by_ch",
    "seed_ver_by_ch",
    "seed_inline_by_ch",
    "stage2_rows",
)


# meiva:note
# Refuse a checkpoint-postgres release whose private extension surface this adapter lost.
def verify_private_surface(surface: PrivateSurface) -> None:
    for name, expected, found in (
        ("stage-2 row", _EXPECTED_STAGE2_FIELDS, surface.stage2_row_fields),
        ("writes_sort_key", _EXPECTED_WRITES_SORT_KEY, surface.writes_sort_key_parameters),
        ("_get_overwrite", _EXPECTED_OVERWRITE_READER, surface.overwrite_reader_parameters),
        ("_ingest_stage1_page", _EXPECTED_INGEST_PAGE, surface.ingest_page_parameters),
        ("_try_advance_walks", _EXPECTED_ADVANCE_WALKS, surface.advance_walks_parameters),
        (
            "_build_delta_channels_writes_history",
            _EXPECTED_BUILD_HISTORY,
            surface.build_history_keywords,
        ),
    ):
        if found != expected:
            raise RuntimeError(
                f"checkpoint-postgres {name} changed: this adapter reads it, expected "
                f"{list(expected)} and found {list(found)}. Pin the release this adapter was "
                "written against (pyproject.toml) and re-check the reset reader against it."
            )


# meiva:note
# The surface those objects present. A caller names the objects to read; the savers below name
# the installed dependency, and a test names a stand-in to state what a changed release looks
# like.
def surface_of(
    *,
    stage2_row: object,
    sort_key: Callable[..., object],
    overwrite_reader: Callable[..., object],
    base_saver: type,
) -> PrivateSurface:
    return PrivateSurface(
        stage2_row_fields=tuple(getattr(stage2_row, "__annotations__", {})),
        writes_sort_key_parameters=_parameters(sort_key),
        overwrite_reader_parameters=_parameters(overwrite_reader),
        ingest_page_parameters=_entry_parameters(base_saver, "_ingest_stage1_page"),
        advance_walks_parameters=_entry_parameters(base_saver, "_try_advance_walks"),
        build_history_keywords=_without_self(
            _entry_parameters(base_saver, "_build_delta_channels_writes_history")
        ),
    )


# meiva:note
# The surface the installed dependency presents: what a saver verifies itself against.
def installed_private_surface() -> PrivateSurface:
    return surface_of(
        stage2_row=_DeltaStage2Row,
        sort_key=writes_sort_key,
        overwrite_reader=_get_overwrite,
        base_saver=BasePostgresSaver,
    )


# meiva:note
# One method as the class holds it: `vars` keeps a staticmethod descriptor, which `signature`
# unwraps to the parameters the class presents.
def _entry_parameters(base_saver: type, name: str) -> tuple[str, ...]:
    entry = object_of(vars(base_saver).__getitem__, name)
    if not callable(entry):
        raise TypeError(f"{base_saver.__name__}.{name} is not callable")
    return _parameters(entry)


def _parameters(target: Callable[..., object]) -> tuple[str, ...]:
    return tuple(signature(target).parameters)


def _without_self(parameters: tuple[str, ...]) -> tuple[str, ...]:
    return parameters[1:] if parameters[:1] == ("self",) else parameters


def body_key_batches(keys: Sequence[WriteKey]) -> Generator[list[WriteKey]]:
    batch: list[WriteKey] = []
    size = 0
    for key in keys:
        if batch and (size + key.size > BODY_BATCH_BYTES or len(batch) >= _BODY_BATCH_ROWS):
            yield batch
            batch, size = [], 0
        batch.append(key)
        size += key.size
    if batch:
        yield batch


def _replay_order(keys: Sequence[WriteKey]) -> list[WriteKey]:
    # meiva:note
    # The reset cut follows the replay order — chain position first, then writes_sort_key inside one checkpoint — so it never depends on database collation.
    ordered = sorted(
        keys,
        key=lambda key: writes_sort_key(key.task_path, key.task_id, key.idx),
        reverse=True,
    )
    ordered.sort(key=lambda key: key.depth)
    return ordered


def _resets_messages(value: object) -> bool:
    if _get_overwrite(value)[0]:
        return True
    messages = convert_to_messages(message_group(value))
    return any(isinstance(m, RemoveMessage) and m.id == REMOVE_ALL_MESSAGES for m in messages)


def _budgeted_batches(
    keys: Sequence[WriteKey], budget: CheckpointQuoteBudget | None
) -> Generator[list[WriteKey]]:
    for batch in body_key_batches(keys):
        if budget is not None:
            budget.take_bytes(sum(key.size for key in batch))
        yield batch


def _fetch_suffix(
    saver: BasePostgresSaver,
    keys: Sequence[WriteKey],
    thread: str,
    namespace: str,
    target: str,
    budget: CheckpointQuoteBudget | None,
) -> Generator[_Query, _Rows, tuple[list[_DeltaStage2Row], bool]]:
    rows: list[_DeltaStage2Row] = []
    body_bytes = body_rows = body_batches = 0
    reset = False
    decode = saver.serde.loads_typed
    for batch in _budgeted_batches(keys, budget):
        fetched = _STAGE2_ROWS.validate_python(
            (
                yield (
                    _WRITE_BODIES_SQL,
                    (
                        [k.checkpoint_id for k in batch],
                        [k.task_id for k in batch],
                        [k.idx for k in batch],
                        thread,
                        namespace,
                    ),
                )
            )
        )
        if len(fetched) != len(batch):
            raise RuntimeError("message history changed while reading its write bodies")
        body_batches += 1
        body_rows += len(fetched)
        body_bytes += sum(len(row.get("blob") or b"") for row in fetched)
        for row in fetched:
            blob = row.get("blob")
            kind = row.get("type")
            if blob is None or kind is None:
                raise RuntimeError("a message write has no body")
            rows.append(row)
            if _resets_messages(object_of(decode, (kind, blob))):
                reset = True
                break
        if reset:
            break
    logger.info(
        "read message history suffix",
        event="delta_message_suffix",
        thread_id=thread,
        checkpoint_ns=namespace,
        checkpoint_id=target,
        candidate_writes=len(keys),
        fetched_rows=body_rows,
        fetched_bytes=body_bytes,
        body_batches=body_batches,
        retained_writes=len(rows),
        reset_found=reset,
    )
    return rows, reset


# meiva:note
# One entry of a config's `configurable` mapping that must be text.
def _identity_text(identity: Mapping[str, object], key: str, default: str | None = None) -> str:
    value = identity[key] if default is None else identity.get(key, default)
    if not isinstance(value, str):
        raise TypeError(f"checkpoint config {key!r} must be text, got {type(value).__name__}")
    return value


def _history_queries(
    saver: BasePostgresSaver, config: RunnableConfig, budget: CheckpointQuoteBudget | None = None
) -> Generator[_Query, _Rows, dict[str, DeltaChannelHistory]]:
    """Share exact query, ordering and reset semantics across both saver APIs."""
    configurable = config.get("configurable")
    if configurable is None:
        raise KeyError("configurable")
    identity = object_mapping(configurable)
    thread = _identity_text(identity, "thread_id")
    namespace = _identity_text(identity, "checkpoint_ns", "")
    target = _identity_text(identity, "checkpoint_id")
    params = (thread, namespace, target, thread, namespace)
    if budget is None:
        ancestors = yield _ANCESTORS_SQL, (*params, None)
    else:
        ancestors = yield _QUOTE_ANCESTORS_SQL, (*params, budget.rows_left, budget.bytes_left)
        budget.take_rows(len(ancestors))
        budget.take_bytes(sum(_db_count(row, "inline_size") for row in ancestors))
    parents: dict[str, str | None] = {}
    versions: list[dict[str, str | None]] = [{}]
    blobs: list[dict[str, bool]] = [{}]
    inline: list[dict[str, object]] = [{}]
    chains: dict[str, list[str]] = {"messages": []}
    seeds: dict[str, str | None] = {"messages": None}
    seed_inline: dict[str, object] = {}
    saver._ingest_stage1_page(ancestors, ["messages"], parents, versions, blobs, inline)
    saver._try_advance_walks(
        target,
        ["messages"],
        parents,
        versions,
        blobs,
        inline,
        chains,
        seeds,
        seed_inline,
        {},
        set(),
    )
    keys = yield from _fetch_keys(chains["messages"], thread, namespace, budget)
    rows, reset = yield from _fetch_suffix(saver, keys, thread, namespace, target, budget)
    # A root can legitimately start without a seed. A missing ancestor cannot:
    # its omitted writes could change every value. A real reset cuts that prefix.
    parent = object_mapping(ancestors[-1])["parent_checkpoint_id"] if ancestors else None
    if (
        not reset
        and seeds["messages"] is None
        and "messages" not in seed_inline
        and parent is not None
        and parent not in parents
    ):
        raise RuntimeError(f"delta messages ancestry is incomplete at checkpoint {parent}")
    if reset:
        seeds["messages"] = None
        seed_inline.clear()
    if seeds["messages"] is not None and "messages" not in seed_inline:
        rows.extend((yield from _fetch_seed(thread, namespace, seeds["messages"], budget)))
    return saver._build_delta_channels_writes_history(
        channels=["messages"],
        chain_by_ch=chains,
        seed_ver_by_ch=seeds,
        seed_inline_by_ch=seed_inline,
        stage2_rows=rows,
    )


def _fetch_keys(
    chain: Sequence[str], thread: str, namespace: str, budget: CheckpointQuoteBudget | None
) -> Generator[_Query, _Rows, list[WriteKey]]:
    keys = _replay_order(
        _WRITE_KEYS.validate_python(
            (
                yield (
                    _WRITE_KEYS_SQL,
                    (
                        chain,
                        thread,
                        namespace,
                        budget.rows_left + 1 if budget is not None else None,
                    ),
                )
            )
        )
    )
    if budget is not None:
        budget.take_rows(len(keys))
    return keys


def _fetch_seed(
    thread: str, namespace: str, seed: str | None, budget: CheckpointQuoteBudget | None
) -> Generator[_Query, _Rows, list[_DeltaStage2Row]]:
    params = (thread, namespace, seed)
    if budget is not None:
        sizes = yield _SEED_SIZE_SQL, params
        budget.take_bytes(sum(_db_count(row, "size") for row in sizes))
    return _STAGE2_ROWS.validate_python((yield _SEED_SQL, params))


def _db_count(row: DictRow, column: str) -> int:
    value = object_mapping(row).get(column)
    if type(value) is not int:
        raise ValueError(f"Expected an integer checkpoint size in {column}")
    return value


class HistoryPostgresSaver(PostgresSaver):
    # meiva:note
    # Verified before the saver exists: a dependency release that reshapes the private surface
    # above must fail at construction, never as a mis-cut message reset during a replay.
    def __init__(
        self,
        conn: SyncSaverConnection,
        pipe: Pipeline | None = None,
        serde: SerializerProtocol | None = None,
        *,
        surface: PrivateSurface | None = None,
        quote_budget: CheckpointQuoteBudget | None = None,
    ) -> None:
        verify_private_surface(installed_private_surface() if surface is None else surface)
        super().__init__(conn, pipe, serde)
        self._quote_budget = quote_budget

    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]:
        if list(channels) != ["messages"] or not get_checkpoint_id(config):
            return super().get_delta_channel_history(config=config, channels=channels)
        queries = _history_queries(self, config, self._quote_budget)
        rows: _Rows = []
        started = False
        with self._cursor() as cursor:
            while True:
                try:
                    sql, params = queries.send(rows) if started else next(queries)
                    started = True
                except StopIteration as result:
                    return _HISTORIES.validate_python(held_value(result))
                cursor.execute(sql, params, binary=True)
                rows = cursor.fetchall()


class HistoryAsyncPostgresSaver(AsyncPostgresSaver):
    # meiva:note
    # Verified before the saver exists: a dependency release that reshapes the private surface
    # above must fail at construction, never as a mis-cut message reset during a replay.
    def __init__(
        self,
        conn: AsyncSaverConnection,
        pipe: AsyncPipeline | None = None,
        serde: SerializerProtocol | None = None,
        *,
        surface: PrivateSurface | None = None,
    ) -> None:
        verify_private_surface(installed_private_surface() if surface is None else surface)
        super().__init__(conn, pipe, serde)

    async def aget_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]:
        if list(channels) != ["messages"] or not get_checkpoint_id(config):
            return await super().aget_delta_channel_history(config=config, channels=channels)
        queries = _history_queries(self, config)
        rows: _Rows = []
        started = False
        async with self._cursor() as cursor:
            while True:
                try:
                    sql, params = queries.send(rows) if started else next(queries)
                    started = True
                except StopIteration as result:
                    return _HISTORIES.validate_python(held_value(result))
                await cursor.execute(sql, params, binary=True)
                rows = await cursor.fetchall()
