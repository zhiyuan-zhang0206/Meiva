"""The inbox an MCP caller reads and acknowledges itself."""

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from sqlite3 import Connection
from uuid import UUID

from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.quote import HostChatQuote, host_chat_quote, quoted_context
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus
from base.api_contracts.host.self_capability import InboxMessageEvent
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_sequence
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    SenderLookup,
    bridge_home,
    inbound_content,
    inbound_peer_for,
    inbound_source,
    record_free_home,
)
from meiva_meta_harness.domain.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_fact,
    read_inbound_received_times,
)
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4

_TIMELINE_STORE = TimelineStoreV4()


def require_record_free(conn: Connection) -> None:
    if not record_free_home(conn):
        raise PermissionError("The caller has no record-free home here")


def require_bridge(conn: Connection) -> None:
    if not bridge_home(conn):
        raise PermissionError("The caller has no claimed session here")


@dataclass(frozen=True, slots=True)
class ClientInbox:
    """One kind of client-owned home; `require` refuses every other home."""

    writes: HostLocalWrites
    sender_lookup: SenderLookup
    require: Callable[[Connection], None]

    @contextmanager
    def open(self, agent: UUID, *, write: bool) -> Generator[Connection]:
        with self.writes.local_turn_transaction(agent, write=write) as (conn, state):
            if not state.writable:
                raise PermissionError("The client requires its writable home")
            self.require(conn)
            yield conn

    def message(self, agent: UUID, inbox_id: int) -> dict[str, object]:
        with self.open(agent, write=False) as conn:
            fact = _require_fact(conn, agent, inbox_id)
            received = read_inbound_received_times(conn, (inbox_id,)).get(inbox_id)
        return self._render(fact, received)

    def event(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        agent_alias: int | None,
        created_at_fallback: str,
    ) -> InboxMessageEvent:
        with self.open(agent, write=False) as conn:
            fact = _require_fact(conn, agent, inbox_id)
            received = read_inbound_received_times(conn, (inbox_id,)).get(inbox_id)
        source, from_alias, content, _quote = self._parts(fact)
        return InboxMessageEvent(
            inbox_id=fact.receipt.inbox_id,
            agent_uuid=str(agent),
            agent_alias=agent_alias,
            from_principal=source,
            from_alias=from_alias,
            content=content,
            created_at=received or created_at_fallback,
            delivery=fact.delivery,
        )

    def _render(self, fact: HostInboundFact, received: str | None) -> dict[str, object]:
        source, from_alias, content, quote = self._parts(fact)
        return {
            "id": fact.receipt.inbox_id,
            "from_principal": source,
            "from_alias": from_alias,
            "content": content,
            "created_at": received,
            "operation_key": fact.receipt.operation_key.value,
            "delivery": fact.delivery.value,
            "quote": None if quote is None else quote.model_dump(mode="json"),
        }

    def _parts(self, fact: HostInboundFact) -> tuple[str, int | None, str, HostChatQuote | None]:
        source = inbound_source(fact)
        peer = inbound_peer_for(source, self.sender_lookup, fact)
        quote = host_chat_quote(fact.payload_json)
        content = wrap_inbound(
            quoted_context(inbound_content(fact), quote),
            source,
            inputs=TimestampPolicy.off(),
            peer=peer,
        )
        return source, None if peer is None else peer.alias, content, quote

    def pull(
        self, agent: UUID, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        if not 0 <= after_id <= MAX_SEQ or not 1 <= limit <= 100:
            raise ValueError("Invalid ordinary inbox page")
        with self.open(agent, write=False) as conn:
            rows = object_sequence(
                conn.execute(
                    "SELECT i.id FROM host_inbox i WHERE i.id>? AND i.kind<>? AND (? OR NOT EXISTS "
                    "(SELECT 1 FROM host_client_inbox_ack a WHERE a.inbox_id=i.id)) ORDER BY i.id LIMIT ?",
                    (after_id, InboxKind.RETIRED.value, not unread_only, limit),
                ).fetchall()
            )
            ids: list[int] = []
            for row in rows:
                match row:
                    case (int() as identifier,):
                        ids.append(identifier)
                    case _:
                        raise ValueError("Invalid record-free inbox row")
            facts = [_require_fact(conn, agent, inbox_id) for inbox_id in ids]
            received = read_inbound_received_times(conn, tuple(ids))
        return [self._render(fact, received.get(fact.receipt.inbox_id)) for fact in facts]

    def ack(self, agent: UUID, inbox_ids: Sequence[int]) -> int:
        with self.open(agent, write=True) as conn:
            acked = conn.executemany(
                "INSERT INTO host_client_inbox_ack (inbox_id) SELECT id FROM host_inbox WHERE id=? "
                "ON CONFLICT DO NOTHING",
                ((inbox_id,) for inbox_id in inbox_ids),
            ).rowcount
            for inbox_id in inbox_ids:
                existing = _TIMELINE_STORE.get_item_by_inbox_id(conn, inbox_id)
                if existing is not None and existing.status is TimelineItemStatus.PENDING:
                    _ = _TIMELINE_STORE.upsert_item(
                        conn,
                        TimelineItemWrite(
                            item_id=existing.item_id,
                            turn_id=existing.turn_id,
                            parent_item_id=existing.parent_item_id,
                            kind=existing.kind,
                            status=TimelineItemStatus.COMPLETED,
                            note_type=existing.note_type,
                            note_harness=existing.note_harness,
                            source=existing.source,
                            show_timestamp=existing.show_timestamp,
                            payload=existing.payload,
                            body_state=existing.body_state,
                            created_at=existing.created_at,
                            started_at=existing.started_at,
                            ended_at=existing.ended_at,
                            inbox_id=existing.inbox_id,
                            meta=existing.meta,
                        ),
                    )
            return acked


def _require_fact(conn: Connection, agent: UUID, inbox_id: int) -> HostInboundFact:
    fact = read_inbound_fact(conn, agent, inbox_id)
    if fact is None:
        raise ValueError("Ordinary inbox item is unavailable")
    return fact
