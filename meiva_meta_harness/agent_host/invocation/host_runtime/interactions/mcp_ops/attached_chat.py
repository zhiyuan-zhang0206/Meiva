"""A backwards Chat window over the ordinary ledger and durable Bridge projections."""

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import groupby
from sqlite3 import Connection
from uuid import UUID

from base.api_contracts.conversation.live_cursor import AttachedCursor
from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeProjection
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.history.page_assembly import PageAssembly
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
    bridge_home,
    inbound_source,
    record_free_home,
)
from meiva_meta_harness.domain.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_fact,
    read_inbound_received_times,
)
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import publication_by_id
from meiva_meta_harness.domain.to_user.delivery.timeline_row import latest_timeline_seq

from ..bridge_daemon.projection import (
    read_projected_status,
    read_projection_epoch,
    read_projection_high_watermark,
    read_projection_page,
)
from ..timeline_turn import input_metadata_fields
from .attached_status import ActiveBridgeBinding


class AttachedCursorStaleError(ValueError):
    """The record or binding that supplied the page has changed."""


@dataclass(frozen=True, slots=True)
class Group:
    entries: tuple[dict[str, object], ...]
    time: datetime | None
    before: int


def _stamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    ts = datetime.fromisoformat(value)
    return ts.astimezone(UTC) if ts.utcoffset() is not None else None


def _inbox_group(conn: Connection, fact: HostInboundFact, user: str, *, seq: int) -> Group:
    idx = fact.receipt.inbox_id
    stamp = _stamp(read_inbound_received_times(conn, (idx,)).get(idx))
    acked = (
        conn.execute(
            "SELECT 1 FROM host_client_inbox_ack WHERE inbox_id=?",
            (idx,),
        ).fetchone()
        is not None
    )
    origin = fact.receipt.principal.value
    from_user = origin in (user, "user")
    is_user = from_user and inbound_source(fact) == "user"
    entry: dict[str, object] = {
        "inbox_id": idx,
        "inbox_id_decimal": str(idx),
        "timeline_key": f"inbox:{idx}",
        "timeline_seq": str(seq),
        "status": "completed" if acked else "received",
        "input": fact.content,
        "reply": None,
        "input_source": "user" if is_user else "other",
        "input_origin": "system" if from_user and not is_user else origin,
        "kind": fact.kind,
        "delivery": fact.delivery.value,
    }
    if stamp is not None:
        entry["input_created_at"] = stamp.isoformat()
    entry.update(input_metadata_fields(fact, user_chat=is_user and fact.kind == "chat"))
    return Group((entry,), stamp, seq - 1)


def _publication_group(conn: Connection, publication_id: int, *, seq: int) -> Group:
    pub = publication_by_id(conn, publication_id)
    if pub is None or pub.content is None:
        raise ValueError("Attached publication timeline row has no inline publication")
    entry: dict[str, object] = {
        "inbox_id": pub.id,
        "inbox_id_decimal": str(pub.id),
        "timeline_key": f"publication:{pub.id}",
        "timeline_seq": str(seq),
        "publication_seq": str(seq),
        "status": "completed",
        "input": "",
        "reply": pub.content,
        "entry_kind": "display_to_user",
        "publication_id": pub.id,
        "publication_id_decimal": str(pub.id),
        "reply_created_at": pub.created_at.isoformat(),
        "suggestions": pub.suggestions,
    }
    return Group((entry,), pub.created_at, seq - 1)


_NATIVE_FETCH = 32
_NATIVE_GROUP_BYTES = 256 * 1024


def _native_group(binding: BridgeBinding, projections: list[BridgeProjection]) -> Group:
    first = projections[-1]
    parts = [part.item for part in reversed(projections)]
    started = next((item.created_at for item in parts if item.created_at), None)
    ended = next((item.created_at for item in reversed(parts) if item.created_at), None)
    entry: dict[str, object] = {
        "inbox_id": first.position,
        "inbox_id_decimal": str(first.position),
        "timeline_key": f"native:{binding.binding_id}:{first.provider_item_id}",
        "entry_kind": "display_to_user",
        "input": "",
        "reply": None,
        "status": "completed",
        "started_at": started,
        "ended_at": ended,
        "native_items": tuple(
            item.model_copy(update={"user_facing": False}).model_dump(mode="json") for item in parts
        ),
    }
    return Group((entry,), _stamp(ended), first.position - 1)


def _native_projections(
    conn: Connection,
    binding: BridgeBinding,
    *,
    through: int,
) -> Iterator[BridgeProjection]:
    while through > 0:
        page = read_projection_page(
            conn, binding.binding_id, binding.generation, through=through, limit=_NATIVE_FETCH
        )
        yield from page
        if len(page) < _NATIVE_FETCH:
            return
        through = page[-1].position - 1


def _native_page(
    conn: Connection,
    binding: BridgeBinding | None,
    *,
    through: int,
) -> Iterator[Group]:
    if binding is None:
        return
    projections = _native_projections(conn, binding, through=through)
    for _, turn in groupby(projections, key=lambda item: item.provider_turn_id):
        batch: list[BridgeProjection] = []
        size = 0
        for item in turn:
            needed = len(item.item.model_dump_json().encode())
            if batch and size + needed > _NATIVE_GROUP_BYTES:
                yield _native_group(binding, batch)
                batch, size = [], 0
            batch.append(item)
            size += needed
        if batch:
            yield _native_group(binding, batch)


def _cursor_facts(conn: Connection, binding: BridgeBinding | None) -> tuple[str, str]:
    if binding is None:
        return "record-free", ""
    epoch = read_projection_epoch(conn, binding.binding_id, binding.generation)
    return binding.binding_id, f"{binding.generation}.{epoch}"


def _choose(candidates: dict[str, Group]) -> str:
    # Only compare current source heads. A clock regression inside a source never reorders it.
    ranks = {"native": 0, "mmh": 1}
    return max(
        candidates,
        key=lambda name: (candidates[name].time or datetime.min.replace(tzinfo=UTC), ranks[name]),
    )


def _mmh_page(
    conn: Connection,
    agent: UUID,
    through: int,
    limit: int,
    user: str,
) -> Iterator[Group]:
    if through <= 0:
        return
    rows = object_sequence(
        conn.execute(
            """
            SELECT seq, kind, inbox_id, publication_id
            FROM agent_timeline_row
            WHERE kind IN ('inbox', 'publication') AND seq <= ?
            ORDER BY seq DESC LIMIT ?
            """,
            (through, limit),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (int() as seq, "inbox", int() as inbox_id, None):
                fact = read_inbound_fact(conn, agent, inbox_id)
                if fact is None:
                    raise ValueError("Attached timeline inbox row disappeared")
                yield _inbox_group(conn, fact, user, seq=seq)
            case (int() as seq, "publication", None, int() as publication_id):
                yield _publication_group(conn, publication_id, seq=seq)
            case _:
                raise ValueError("Malformed attached timeline row")


def _page(
    conn: Connection,
    agent: UUID,
    binding: BridgeBinding | None,
    position: AttachedCursor,
    *,
    limit: int,
    user: str,
) -> dict[str, object]:
    streams = {
        "mmh": _mmh_page(conn, agent, position.mmh_seq, limit + 1, user),
        "native": _native_page(conn, binding, through=position.native),
    }
    heads = {name: row for name, it in streams.items() if (row := next(it, None)) is not None}
    assembly: PageAssembly[dict[str, object], AttachedCursor] = PageAssembly(512 * 1024)
    for _ in range(limit):
        if not heads:
            break
        source = _choose(heads)
        group = heads[source]
        updated = (
            replace(position, native=group.before)
            if source == "native"
            else replace(position, mmh_seq=group.before)
        )
        size = sum(len(str(entry).encode()) for entry in group.entries)
        if not assembly.append(group.entries, before=updated, size=size):
            break
        position = updated
        next_group = next(streams[source], None)
        if next_group is None:
            del heads[source]
        else:
            heads[source] = next_group
    next_position = assembly.continuation(more=bool(heads))
    return {
        "entries": assembly.entries,
        "next_cursor": None if next_position is None else next_position.encode(),
    }


def _position(
    conn: Connection, binding: BridgeBinding | None, *, before: str | None
) -> AttachedCursor:
    binding_id, signature = _cursor_facts(conn, binding)
    if before is not None:
        cursor = AttachedCursor.decode(before)
        if cursor.binding != binding_id or (cursor.upper > 0 and cursor.signature != signature):
            raise AttachedCursorStaleError("Attached Chat projection changed")
        return cursor
    upper = (
        0
        if binding is None
        else read_projection_high_watermark(conn, binding.binding_id, binding.generation)
    )
    return AttachedCursor(
        binding_id, signature if upper else "", upper, upper, latest_timeline_seq(conn)
    )


async def attached_chat_page(
    writes: HostLocalWrites,
    agent: UUID,
    *,
    before: str | None,
    limit: int,
    user: str,
    authorize: HostScopeCheck | None,
    clock: Callable[[], datetime],
    active_binding: ActiveBridgeBinding | None,
) -> dict[str, object] | None:
    def read() -> dict[str, object] | None:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
            if not bridge_home(conn) and not record_free_home(conn):
                if before is not None:
                    raise AttachedCursorStaleError("Attached Chat binding changed")
                return None
            binding = None if authorize is None or active_binding is None else active_binding(agent)
            position = _position(conn, binding, before=before)
            page = _page(conn, agent, binding, position, limit=limit, user=user)
            if before is None:
                page["server_now"] = clock().astimezone(UTC).isoformat()
                if binding is not None:
                    page["attached_run_status"] = read_projected_status(
                        conn, binding.binding_id, binding.generation
                    )
            return page

    return await asyncio.to_thread(read)
