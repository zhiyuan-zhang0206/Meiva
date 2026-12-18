"""MCP delivery from the current writable ordinary home to its paired client."""

import asyncio
import logging
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from hmac import compare_digest
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox.host_write import InboundRequest, NotCurrentHostError
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.quote import host_chat_quote, quoted_context
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalWrites,
    read_client_binding,
    validate_client_input,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    SenderLookup,
    inbound_content,
    inbound_peer,
    inbound_source,
)
from services.agent_runner.external_mcp import EventHub
from services.agent_runner.external_mcp.client_inbox import ClientScope, client_stream_key

_log = logging.getLogger(__name__)


@dataclass(slots=True)
class AttachedInbox:
    writes: HostLocalWrites
    active: set[UUID]
    hub: EventHub
    sender_lookup: SenderLookup | None = None

    def hint(self, agent: UUID, loop: asyncio.AbstractEventLoop) -> None:
        if agent not in self.active:
            return
        try:
            binding = self.writes.client_binding(agent)
        except (OSError, SQLiteError, NotCurrentHostError, ValueError) as exc:
            _log.warning("Client hint unavailable for %s (%s)", agent, type(exc).__name__)
            return
        if binding is not None:
            key = client_stream_key(str(agent), binding.binding_id)
            _ = loop.call_soon_threadsafe(
                partial(self.hub.record_event, "inbox_hint", key, {}, stream_only=True)
            )

    async def selected(self, agent_uuid: str) -> bool:
        try:
            agent = UUID(agent_uuid)
        except ValueError:
            return False
        return (
            agent in self.active
            and await asyncio.to_thread(self.writes.client_binding, agent) is not None
        )

    @contextmanager
    def _scoped(
        self, scope: ClientScope, *, write: bool, cascade_id: str | None = None
    ) -> Generator[tuple[UUID, Connection]]:
        agent = UUID(scope.agent_uuid)
        if agent not in self.active or str(agent) != scope.agent_uuid:
            raise PermissionError("Client binding unavailable")
        verifier = sha256(scope.pairing.encode()).digest()
        with self.writes.local_turn_transaction(agent, write=write) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Client inbox requires the current writable home")
            binding = read_client_binding(conn)
            if (
                binding is None
                or binding.binding_id != scope.binding_id
                or not compare_digest(binding.verifier, verifier)
                or (cascade_id is not None and binding.cascade_id != cascade_id)
            ):
                raise PermissionError("Client binding unavailable")
            yield agent, conn

    async def check(self, scope: ClientScope) -> None:
        def read() -> None:
            with self._scoped(scope, write=False):
                pass

        await asyncio.to_thread(read)

    async def pull(
        self, scope: ClientScope, cascade_id: str, *, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        def read() -> list[HostInboundFact]:
            with self._scoped(scope, write=False, cascade_id=cascade_id) as (agent, conn):
                rows = conn.execute(
                    """
                    SELECT i.id FROM host_inbox AS i
                    WHERE i.id > ? AND NOT EXISTS (
                      SELECT 1 FROM host_client_inbox_ack WHERE inbox_id = i.id
                    )
                    ORDER BY i.id LIMIT ?
                    """,
                    (after_id, limit),
                )
                facts: list[HostInboundFact] = []
                for row in object_sequence(rows.fetchall()):
                    match row:
                        case (int() as inbox_id,):
                            pass
                        case _:
                            raise TypeError("Malformed client inbox ID")
                    fact = read_inbound_fact(conn, agent, inbox_id)
                    if fact is None:
                        raise ValueError("Client inbox item is missing")
                    facts.append(fact)
                return facts

        if not 0 <= after_id <= MAX_SEQ or not 1 <= limit <= 100:
            raise ValueError("Invalid client inbox page")
        return [_render(fact, self.sender_lookup) for fact in await asyncio.to_thread(read)]

    async def ack(self, scope: ClientScope, cascade_id: str, inbox_id: int) -> Mapping[str, object]:
        def commit() -> Mapping[str, object]:
            with self._scoped(scope, write=True, cascade_id=cascade_id) as (agent, conn):
                prior = object_of(
                    conn.execute(
                        "SELECT binding_id FROM host_client_inbox_ack WHERE inbox_id=?", (inbox_id,)
                    ).fetchone
                )
                if prior is not None:
                    return {"acked": 0, "already_acked": prior == (scope.binding_id,)}
                fact = read_inbound_fact(conn, agent, inbox_id)
                if fact is None:
                    return {"acked": 0, "already_acked": False}
                _validate(fact)
                _ = conn.execute(
                    "INSERT INTO host_client_inbox_ack (inbox_id, binding_id) VALUES (?, ?)",
                    (inbox_id, scope.binding_id),
                )
                return {"acked": 1, "already_acked": False}

        return await asyncio.to_thread(commit)


def _validate(fact: HostInboundFact) -> None:
    receipt = fact.receipt
    validate_client_input(
        InboundRequest(
            receipt.agent,
            receipt.principal,
            receipt.operation_key,
            fact.kind,
            fact.content,
            fact.payload_json,
        )
    )


def _render(fact: HostInboundFact, lookup: SenderLookup | None) -> dict[str, object]:
    _validate(fact)
    source = inbound_source(fact)
    turn = HostTurnInput(fact, None, sender_lookup=lookup)
    content = wrap_inbound(
        quoted_context(inbound_content(fact), host_chat_quote(fact.payload_json)),
        source,
        inputs=TimestampPolicy.off(),
        peer=inbound_peer(source, turn),
    )
    return {
        "id": fact.receipt.inbox_id,
        "operation_id": fact.receipt.inbox_operation_id,
        "content": content,
    }
