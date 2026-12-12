import sqlite3
from collections.abc import Iterable, Iterator
from itertools import zip_longest
from typing import Final
from uuid import UUID

from base.agents.history.runtime_locators import MAX_BODY_BATCH, RecordBodyBatch, RecordBodyLocator
from base.agents.runtime_events.provider_binding_evidence import SpanReader as SpanReader
from base.agents.runtime_events.provider_binding_evidence import (
    verify_record_binding as verify_record_binding,
)
from base.agents.runtime_events.provider_binding_model import (
    BindingCheck as BindingCheck,
)
from base.agents.runtime_events.provider_binding_model import (
    BindingConflictError as BindingConflictError,
)
from base.agents.runtime_events.provider_binding_model import (
    BindingFailure as BindingFailure,
)
from base.agents.runtime_events.provider_binding_model import (
    RecordBindingPart as RecordBindingPart,
)
from base.agents.runtime_events.provider_binding_model import (
    RecordBindingRange as RecordBindingRange,
)
from base.agents.runtime_events.provider_binding_model import (
    StagedRecordBindingError as StagedRecordBindingError,
)
from base.agents.runtime_events.provider_binding_model import (
    StoredBinding as StoredBinding,
)
from base.agents.runtime_events.provider_binding_model import (
    UnsupportedHarnessError as UnsupportedHarnessError,
)
from base.agents.runtime_events.provider_binding_schema import (
    binding_savepoint,
    has_binding_table,
)
from base.agents.runtime_events.provider_binding_schema import (
    ensure_binding_schema as ensure_binding_schema,
)
from base.agents.runtime_events.provider_binding_staged import (
    staged_record_binding_batches as staged_record_binding_batches,
)
from base.host.boundary.untyped import object_of, object_sequence

_SELECT_HEADER: Final = (
    "SELECT binding_id, agent_id, epoch, harness, session_id, binding_revision, "
    "placement_revision, record_revision, floor, sealed_end, seal_anchor, start_anchor "
    "FROM provider_record_bindings WHERE binding_id = ?"
)
_INSERT_HEADER: Final = (
    "INSERT INTO provider_record_bindings (binding_id, agent_id, epoch, harness, session_id, "
    "binding_revision, placement_revision, record_revision, floor, sealed_end, seal_anchor, "
    "start_anchor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
)
_SELECT_IDS: Final = "SELECT binding_id FROM provider_record_bindings ORDER BY binding_id"
_SELECT_PARTS: Final = (
    "SELECT part_index, floor, sealed_end, start_anchor, seal_anchor "
    "FROM provider_record_parts WHERE binding_id = ? ORDER BY part_index"
)
_INSERT_PART: Final = (
    "INSERT INTO provider_record_parts "
    "(binding_id, part_index, floor, sealed_end, start_anchor, seal_anchor) VALUES (?,?,?,?,?,?)"
)
_SELECT_LOCATORS: Final = (
    'SELECT seq, source_key, start, "end", block, anchor FROM provider_record_locators '
    "WHERE binding_id = ?"
)
_INSERT_LOCATOR: Final = (
    "INSERT INTO provider_record_locators (binding_id, part_index, seq, source_key, start, "
    '"end", block, anchor) VALUES (?,?,?,?,?,?,?,?)'
)


def import_record_binding(
    conn: sqlite3.Connection, batch: RecordBodyBatch, *, start_anchor: str
) -> bool:
    if batch.harness != "claude_code":
        raise UnsupportedHarnessError(f"The single-batch Claude import cannot take {batch.harness}")
    scope = RecordBindingRange.model_validate(
        batch.model_dump(exclude={"locators"}) | {"start_anchor": start_anchor}
    )
    part = RecordBindingPart(
        floor=batch.floor,
        sealed_end=batch.sealed_end,
        start_anchor=start_anchor,
        seal_anchor=batch.seal_anchor,
        locators=batch.locators,
    )
    return import_record_bindings(conn, scope, (part,))


def import_record_bindings(
    conn: sqlite3.Connection, scope: RecordBindingRange, parts: Iterable[RecordBindingPart]
) -> bool:
    if not conn.in_transaction:
        raise ValueError("A provider binding import needs the caller's open write transaction")
    scope = RecordBindingRange.model_validate(scope.model_dump())
    with binding_savepoint(conn):
        stored = read_record_binding_range(conn, scope.binding_id)
        wanted = _checked_parts(scope, parts)
        if stored is not None:
            if stored != scope or any(
                saved != incoming
                for saved, incoming in zip_longest(_read_parts(conn, stored), wanted)
            ):
                raise BindingConflictError(str(scope.binding_id))
            return True
        _insert_scope(conn, scope)
        for index, part in enumerate(wanted):
            _insert_part(conn, str(scope.binding_id), index, part)
    return False


def _checked_parts(
    scope: RecordBindingRange, parts: Iterable[RecordBindingPart]
) -> Iterator[RecordBindingPart]:
    end, anchor = scope.floor, scope.start_anchor
    previous: RecordBindingPart | None = None
    for input_part in parts:
        part = RecordBindingPart.model_validate(
            input_part.model_dump()
            | {"locators": tuple(sorted(input_part.locators, key=lambda row: (row.start, row.seq)))}
        )
        if part.sealed_end > scope.sealed_end:
            raise BindingConflictError(f"Provider binding {scope.binding_id} part exceeds its seal")
        if part.floor == end and part.start_anchor == anchor:
            end, anchor = part.sealed_end, part.seal_anchor
        elif not _same_sealed_row(previous, part):
            raise BindingConflictError(f"Provider binding {scope.binding_id} parts must join")
        yield part
        previous = part
    if (end, anchor) != (scope.sealed_end, scope.seal_anchor):
        raise BindingConflictError(
            f"Provider binding {scope.binding_id} parts do not reach its seal"
        )


def _same_sealed_row(previous: RecordBindingPart | None, part: RecordBindingPart) -> bool:
    return (
        previous is not None
        and bool(previous.locators and part.locators)
        and (part.floor, part.sealed_end, part.start_anchor, part.seal_anchor)
        == (previous.floor, previous.sealed_end, previous.start_anchor, previous.seal_anchor)
        and all(
            (row.start, row.end, row.anchor)
            == (part.floor, part.sealed_end, part.locators[0].anchor)
            for row in (*previous.locators, *part.locators)
        )
    )


def _insert_scope(conn: sqlite3.Connection, scope: RecordBindingRange) -> None:
    _ = conn.execute(
        _INSERT_HEADER,
        (
            str(scope.binding_id),
            scope.agent_id,
            scope.epoch,
            scope.harness,
            scope.session_id,
            scope.binding_revision,
            scope.placement_revision,
            scope.record_revision,
            scope.floor,
            scope.sealed_end,
            scope.seal_anchor,
            scope.start_anchor,
        ),
    )


def _insert_part(
    conn: sqlite3.Connection, binding_id: str, index: int, part: RecordBindingPart
) -> None:
    _ = conn.execute(
        _INSERT_PART,
        (binding_id, index, part.floor, part.sealed_end, part.start_anchor, part.seal_anchor),
    )
    _ = conn.executemany(
        _INSERT_LOCATOR,
        (
            (binding_id, index, row.seq, row.source_key, row.start, row.end, row.block, row.anchor)
            for row in part.locators
        ),
    )


def read_record_binding_range(
    conn: sqlite3.Connection, binding_id: UUID
) -> RecordBindingRange | None:
    header = object_of(conn.execute(_SELECT_HEADER, (str(binding_id),)).fetchone)
    return None if header is None else _scope(header)


def iter_record_binding_batches(
    conn: sqlite3.Connection, binding_id: UUID
) -> Iterator[RecordBindingPart]:
    scope = read_record_binding_range(conn, binding_id)
    if scope is not None:
        yield from _read_parts(conn, scope)


def _read_parts(conn: sqlite3.Connection, scope: RecordBindingRange) -> Iterator[RecordBindingPart]:
    if not has_binding_table(conn, "provider_record_parts"):
        yield RecordBindingPart(
            floor=scope.floor,
            sealed_end=scope.sealed_end,
            start_anchor=scope.start_anchor,
            seal_anchor=scope.seal_anchor,
            locators=_part_locators(conn, str(scope.binding_id)),
        )
        return
    yield from _checked_parts(scope, _persisted_parts(conn, str(scope.binding_id)))


def _persisted_parts(conn: sqlite3.Connection, binding_id: str) -> Iterator[RecordBindingPart]:
    parts = conn.execute(_SELECT_PARTS, (binding_id,))
    expected = 0
    while (row := object_of(parts.fetchone)) is not None:
        match row:
            case (int() as index, int() as floor, int() as end, str() as start, str() as seal):
                if index != expected:
                    raise ValueError("Missing provider binding part")
                yield RecordBindingPart(
                    floor=floor,
                    sealed_end=end,
                    start_anchor=start,
                    seal_anchor=seal,
                    locators=_part_locators(conn, binding_id, index),
                )
                expected += 1
            case _:
                raise ValueError("Malformed provider binding part")


def _part_locators(
    conn: sqlite3.Connection, binding_id: str, index: int | None = None
) -> tuple[RecordBodyLocator, ...]:
    if index is None:
        rows = conn.execute(f"{_SELECT_LOCATORS} ORDER BY start, seq", (binding_id,))
    else:
        rows = conn.execute(
            f"{_SELECT_LOCATORS} AND part_index = ? ORDER BY start, seq", (binding_id, index)
        )
    return tuple(_locator(row) for row in object_sequence(rows.fetchmany(MAX_BODY_BATCH + 1)))


def read_record_binding(conn: sqlite3.Connection, binding_id: UUID) -> StoredBinding | None:
    scope = read_record_binding_range(conn, binding_id)
    if scope is None:
        return None
    parts = _read_parts(conn, scope)
    first = next(parts, None)
    if first is None or not first.locators or next(parts, None) is not None:
        raise ValueError(f"Provider binding {binding_id} requires the batch read interface")
    return StoredBinding(first.body_batch(scope), first.start_anchor)


def list_record_binding_ids(conn: sqlite3.Connection) -> tuple[UUID, ...]:
    rows = object_sequence(conn.execute(_SELECT_IDS).fetchall())
    return tuple(UUID(_binding_id(row)) for row in rows)


def _binding_id(row: object) -> str:
    match row:
        case (str() as binding_id,):
            return binding_id
        case _:
            raise ValueError("Malformed provider binding id row")


def _scope(header: object) -> RecordBindingRange:
    match header:
        case (
            str() as binding_id,
            int() as agent_id,
            int() as epoch,
            str() as harness,
            str() as session_id,
            int() as binding_revision,
            int() as placement_revision,
            str() as record_revision,
            int() as floor,
            int() as sealed_end,
            str() as seal_anchor,
            str() as start_anchor,
        ):
            return RecordBindingRange.model_validate(
                {
                    "wire_version": 1,
                    "agent_id": agent_id,
                    "epoch": epoch,
                    "harness": harness,
                    "session_id": session_id,
                    "binding_id": UUID(binding_id),
                    "binding_revision": binding_revision,
                    "placement_revision": placement_revision,
                    "record_revision": record_revision,
                    "floor": floor,
                    "sealed_end": sealed_end,
                    "seal_anchor": seal_anchor,
                    "start_anchor": start_anchor,
                }
            )
        case _:
            raise ValueError("Malformed provider binding row")


def _locator(row: object) -> RecordBodyLocator:
    match row:
        case (
            str() as seq,
            str() as source_key,
            int() as start,
            int() as end,
            int() as block,
            str() as anchor,
        ):
            return RecordBodyLocator.model_validate(
                {
                    "seq": seq,
                    "source_key": source_key,
                    "start": start,
                    "end": end,
                    "block": block,
                    "anchor": anchor,
                }
            )
        case _:
            raise ValueError("Malformed provider locator row")
