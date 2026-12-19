"""A backwards Chat window over the ordinary ledger and the selected full record."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from base.agents.history.live_cursor import AttachedCursor
from base.agents.history.live_timeline import PageAssembly
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.harness import record_file
from base.agents.history.transcript_timeline.record.read import read_window
from base.agents.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_fact,
    read_inbound_received_times,
)
from base.agents.to_user.delivery.sqlite_store import (
    publication_by_id,
)
from base.agents.to_user.delivery.timeline_row import latest_timeline_seq
from base.api_contracts.live_chat import AttachedRunStatus
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.session.transcript.record_file import UnreadRows
from services.agent_runner.agent_host.invocation.host_local import (
    ClientBinding,
    HostLocalWrites,
    HostScopeCheck,
    read_client_binding,
    record_free_home,
)

from ..timeline_turn import input_metadata_fields

type ReadRunStatus = Callable[[UUID, str], Awaitable[AttachedRunStatus]]

_log = logging.getLogger(__name__)
_POLICY = ReplyPolicy(explicit_visibility=False, delivery_mode=None)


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


def _signature(path: Path, upper: int) -> str:
    stat = path.stat()
    if stat.st_size < upper:
        raise AttachedCursorStaleError("Selected record was truncated")
    with path.open("rb") as stream:
        _ = stream.seek(max(0, upper - 128))
        anchor = stream.read(min(upper, 128))
    return sha256(f"{stat.st_dev}:{stat.st_ino}:".encode() + anchor).hexdigest()[:32]


def _inbox_group(conn: Connection, fact: HostInboundFact, operator: str, *, seq: int) -> Group:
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
    entry: dict[str, object] = {
        "inbox_id": idx,
        "inbox_id_decimal": str(idx),
        "timeline_key": f"inbox:{idx}",
        "timeline_seq": str(seq),
        "status": "completed" if acked else "received",
        "input": fact.content,
        "reply": None,
        "input_source": "operator" if origin in (operator, "operator") else "other",
        "input_origin": origin,
        "kind": fact.kind,
        "delivery": fact.delivery.value,
    }
    if stamp is not None:
        entry["input_created_at"] = stamp.isoformat()
    entry.update(
        input_metadata_fields(
            fact, user_chat=entry["input_source"] == "operator" and fact.kind == "chat"
        )
    )
    return Group((entry,), stamp, seq - 1)


def _publication_group(conn: Connection, publication_id: int, *, seq: int) -> Group:
    pub = publication_by_id(conn, publication_id)
    if pub is None or pub.content is None:
        raise ValueError("Attached publication timeline row has no inline publication")
    link = object_of(
        conn.execute(
            "SELECT inbox_id FROM host_client_publication_link WHERE publication_id=?",
            (pub.id,),
        ).fetchone
    )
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
    match link:
        case (int() as inbox_id,):
            entry["linked_inbox_id"] = inbox_id
        case _:
            pass
    return Group((entry,), pub.created_at, seq - 1)


def _native_group(binding: ClientBinding, before: int) -> Group:
    window = read_window(
        record_file("antigravity", binding.record_path),
        harness="antigravity",
        limit=1,
        before=before,
        native_session=True,
        policy=_POLICY,
        render_tool=format_tool_use,
        load_sent=lambda _date, _wanted: {},
        unread=UnreadRows(),
    )
    if not window.items:
        return Group((), None, window.before or 0)
    # Keep one Working group and preserve each item's own record identity.
    parts = tuple(window.items)
    opening = parts[0]
    idx = opening.offset + 1
    started = next((_stamp(part.at) for part in parts if part.at), None)
    ended = next((_stamp(part.at) for part in reversed(parts) if part.at), None)
    entry: dict[str, object] = {
        "inbox_id": idx,
        "inbox_id_decimal": str(idx),
        "timeline_key": f"native:{binding.binding_id}:{opening.item.item_id}",
        "entry_kind": "display_to_user",
        "input": "",
        "reply": None,
        "status": "completed",
        "started_at": None if started is None else started.isoformat(),
        "ended_at": None if ended is None else ended.isoformat(),
        "native_items": tuple(
            part.item.model_copy(update={"user_facing": False}).model_dump(mode="json")
            for part in parts
        ),
    }
    return Group((entry,), ended, window.before or 0)


def _initial(conn: Connection, binding: ClientBinding | None, *, native: bool) -> AttachedCursor:
    upper = (
        record_file("antigravity", binding.record_path).complete_end() if binding and native else 0
    )
    return AttachedCursor(
        binding.binding_id if binding else "record-free",
        _signature(binding.record_path, upper) if binding and native and upper > 0 else "",
        upper,
        upper,
        latest_timeline_seq(conn),
    )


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
    operator: str,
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
                yield _inbox_group(conn, fact, operator, seq=seq)
            case (int() as seq, "publication", None, int() as publication_id):
                yield _publication_group(conn, publication_id, seq=seq)
            case _:
                raise ValueError("Malformed attached timeline row")


def _load_native_head(
    binding: ClientBinding | None,
    native: int,
    heads: dict[str, Group],
    native_group: Callable[[ClientBinding, int], Group],
) -> bool:
    if native and binding is not None and "native" not in heads:
        heads["native"] = native_group(binding, native)
    return bool(heads)


def _advance_heads(
    source: str,
    group: Group,
    streams: dict[str, Iterator[Group]],
    heads: dict[str, Group],
    native: int,
) -> int:
    if source == "native":
        return group.before
    head = next(streams[source], None)
    if head is not None:
        heads[source] = head
    return native


def _page(
    conn: Connection,
    agent: UUID,
    binding: ClientBinding | None,
    position: AttachedCursor,
    *,
    limit: int,
    operator: str,
    native_group: Callable[[ClientBinding, int], Group] = _native_group,
) -> dict[str, object]:
    streams = {"mmh": _mmh_page(conn, agent, position.mmh_seq, limit + 1, operator)}
    heads = {name: row for name, it in streams.items() if (row := next(it, None)) is not None}
    assembly: PageAssembly[dict[str, object], AttachedCursor] = PageAssembly(512 * 1024)
    native = position.native
    accepted = 0
    while accepted < limit:
        if not _load_native_head(binding, native, heads, native_group):
            break
        source = _choose(heads)
        group = heads.pop(source)
        updated = (
            replace(position, native=group.before)
            if source == "native"
            else replace(position, mmh_seq=group.before)
        )
        current = position.native if source == "native" else position.mmh_seq
        if group.before >= current:
            raise AttachedCursorStaleError("Attached Chat timeline did not advance")
        if not group.entries:
            position = updated
            native = _advance_heads(source, group, streams, heads, native)
            continue
        size = sum(len(str(entry).encode()) for entry in group.entries)
        if not assembly.append(group.entries, before=updated, size=size):
            heads[source] = group
            break
        position = updated
        accepted += 1
        native = _advance_heads(source, group, streams, heads, native)
    more = bool(heads or native)
    next_position = assembly.continuation(more=more)
    return {
        "entries": assembly.entries,
        "next_cursor": None if next_position is None else next_position.encode(),
    }


async def attached_chat_page(
    writes: HostLocalWrites,
    agent: UUID,
    *,
    before: str | None,
    limit: int,
    operator: str,
    authorize: HostScopeCheck | None,
    clock: Callable[[], datetime],
    read_status: ReadRunStatus | None = None,
) -> dict[str, object] | None:
    def read() -> tuple[dict[str, object], str | None] | None:
        with writes.local_turn_transaction(agent, write=False, authorize=authorize) as (conn, _):
            binding = read_client_binding(conn)
            if binding is None and not record_free_home(conn):
                if before is not None:
                    raise AttachedCursorStaleError("Attached Chat binding changed")
                return None
            native = binding is not None and authorize is not None and binding.record_path.is_file()
            position = (
                _initial(conn, binding, native=native)
                if before is None
                else AttachedCursor.decode(before)
            )
            binding_id = binding.binding_id if binding else "record-free"
            if position.binding != binding_id or (
                position.signature
                and (
                    binding is None
                    or not native
                    or position.signature != _signature(binding.record_path, position.upper)
                )
            ):
                raise AttachedCursorStaleError("Attached Chat record changed")
            page = _page(
                conn,
                agent,
                binding,
                position,
                limit=limit,
                operator=operator,
            )

            return page, binding.binding_id if binding is not None else None

    result = await asyncio.to_thread(read)
    if result is None:
        return None
    page, binding_id = result
    if before is None:
        page["server_now"] = clock().astimezone(UTC).isoformat()
        if authorize is not None and binding_id is not None:
            try:
                status = (
                    await read_status(agent, binding_id)
                    if read_status is not None
                    else "unavailable"
                )
            except Exception as error:
                _log.warning(
                    "Attached timeline status unavailable (%s)",
                    type(error).__name__,
                    exc_info=True,
                )
                status = "unavailable"
            page["attached_run_status"] = status
    return page
