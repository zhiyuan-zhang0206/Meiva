"""MCP delivery from the current writable ordinary home to its paired client."""

import asyncio
import logging
import re
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from hmac import compare_digest
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.inbox.host_write import InboundRequest, NotCurrentHostError, OperationKey
from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.quote import host_chat_quote, quoted_context
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of, object_sequence
from services.agent_runner.agent_host.invocation.host_local import (
    ClientBinding,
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

from .attached_publications import anchored_replies, finalize, publish_explicit
from .attached_status import AttachedRunStatusReader
from .record_free import require_record_free

_log = logging.getLogger(__name__)


def client_claim(client: ClientScope | None) -> Callable[[Connection], None]:
    if client is None:
        return require_record_free

    def check(conn: Connection) -> None:
        _ = paired_binding(conn, client, allow_current=True)

    return check


def paired_binding(
    conn: Connection,
    scope: ClientScope,
    *,
    cascade_id: str | None = None,
    allow_current: bool = False,
) -> ClientBinding:
    binding = read_client_binding(conn)
    verifier = sha256(scope.pairing.encode()).digest()
    if (
        binding is None
        or ((scope.binding_id or not allow_current) and binding.binding_id != scope.binding_id)
        or not compare_digest(binding.verifier, verifier)
        or (cascade_id is not None and binding.cascade_id != cascade_id)
    ):
        raise PermissionError("Client binding unavailable")
    return binding


@dataclass(slots=True)
class AttachedInbox:
    writes: HostLocalWrites
    active: set[UUID]
    hub: EventHub
    attached_status: AttachedRunStatusReader
    sender_lookup: SenderLookup | None = None
    notify: Callable[[UUID], None] | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    record_free_agents: frozenset[UUID] = frozenset()
    record_free_delivery: Callable[[UUID, int], None] | None = None
    held: set[UUID] = field(default_factory=set[UUID], init=False)
    _queue_notices: set[UUID] = field(default_factory=set[UUID], init=False)

    def notify_delivery(self, agent: UUID, inbox_id: int) -> None:
        if agent in self.record_free_agents and self.record_free_delivery is not None:
            try:
                self.record_free_delivery(agent, inbox_id)
            except (OSError, SQLiteError, ValueError) as exc:
                _log.warning("MCP event unavailable for %s (%s)", agent, type(exc).__name__)

    async def watch_records(self, stop: asyncio.Event) -> None:
        signatures: dict[UUID, tuple[object, ...]] = {}
        while not stop.is_set():
            forced = self.changed.is_set()
            self.changed.clear()
            await self._release_queue_notices()
            for agent in self.active:
                try:
                    signature = await asyncio.to_thread(self.record_signature, agent)
                    if forced or signatures.get(agent) != signature:
                        await asyncio.to_thread(self.publish_record_finals, agent)
                        signatures[agent] = signature
                        if self.notify is not None:
                            self.notify(agent)
                except (OSError, SQLiteError, NotCurrentHostError, ValueError) as exc:
                    _log.debug("Attached record unavailable for %s (%s)", agent, type(exc).__name__)
            try:
                _ = await asyncio.wait_for(self.changed.wait(), timeout=1)
            except TimeoutError:
                continue

    def record_signature(self, agent: UUID) -> tuple[object, ...]:
        binding = self.writes.client_binding(agent)
        if binding is None:
            return ()
        stat = binding.record_path.stat()
        return (binding.binding_id, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def hint(self, agent: UUID, loop: asyncio.AbstractEventLoop) -> None:
        if agent not in self.active:
            return
        try:
            binding = self.writes.client_binding(agent)
            latest, cutoff = self._pending_hint_state(agent) if binding is not None else (None, 0)
        except (OSError, SQLiteError, NotCurrentHostError, ValueError) as exc:
            _log.warning("Client hint unavailable for %s (%s)", agent, type(exc).__name__)
            return
        if binding is None or latest is None:
            return
        key = client_stream_key(str(agent), binding.binding_id)
        if latest <= cutoff:
            self._emit_hint(key, loop)
            return
        with suppress(RuntimeError):
            _ = loop.call_soon_threadsafe(self._queue_notice, agent)

    def _emit_hint(self, key: str, loop: asyncio.AbstractEventLoop) -> None:
        with suppress(RuntimeError):
            _ = loop.call_soon_threadsafe(
                partial(self.hub.record_event, "inbox_hint", key, {}, stream_only=True)
            )

    def _queue_notice(self, agent: UUID) -> None:
        self._queue_notices.add(agent)
        self.changed.set()

    def _pending_hint_state(self, agent: UUID) -> tuple[int | None, int]:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            cutoff = _steer_cutoff(conn)
            row = object_of(
                conn.execute(
                    """
                    SELECT inbox.id FROM host_inbox AS inbox
                    WHERE NOT EXISTS (
                        SELECT 1 FROM host_client_inbox_ack AS ack WHERE ack.inbox_id = inbox.id
                    )
                    ORDER BY inbox.id DESC LIMIT 1
                    """
                ).fetchone
            )
            match row:
                case None:
                    return None, cutoff
                case (int() as inbox_id,):
                    return inbox_id, cutoff
                case _:
                    raise ValueError("Malformed client inbox delivery")

    async def _queue_held(self, agent: UUID, binding_id: str) -> bool:
        status = await self.attached_status.read_current(agent, binding_id)
        return status != "idle"

    def _has_pending_queue(self, agent: UUID) -> bool:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, _):
            return (
                conn.execute(
                    """
                    SELECT 1 FROM host_inbox AS inbox
                    WHERE inbox.delivery = ? AND NOT EXISTS (
                        SELECT 1 FROM host_client_inbox_ack AS ack
                        WHERE ack.inbox_id = inbox.id
                    )
                    LIMIT 1
                    """,
                    (InboxDelivery.QUEUE.value,),
                ).fetchone()
                is not None
            )

    async def _release_queue_notices(self) -> None:
        for agent in tuple(self._queue_notices | self.held):
            self._queue_notices.discard(agent)
            if agent not in self.active:
                self.held.discard(agent)
                continue
            try:
                binding = await asyncio.to_thread(self.writes.client_binding, agent)
                if binding is None:
                    self.held.discard(agent)
                    continue
                if await self._queue_held(agent, binding.binding_id):
                    self.held.add(agent)
                    continue
                pending = await asyncio.to_thread(self._has_pending_queue, agent)
                if pending:
                    key = client_stream_key(str(agent), binding.binding_id)
                    _ = self.hub.record_event("inbox_hint", key, {}, stream_only=True)
                self.held.discard(agent)
            except (OSError, SQLiteError, NotCurrentHostError, ValueError) as exc:
                _log.debug(
                    "Client queue release unavailable for %s (%s)", agent, type(exc).__name__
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
        self,
        scope: ClientScope,
        *,
        write: bool,
        cascade_id: str | None = None,
        allow_current: bool = False,
    ) -> Generator[tuple[UUID, Connection, ClientBinding]]:
        agent = UUID(scope.agent_uuid)
        if agent not in self.active or str(agent) != scope.agent_uuid:
            raise PermissionError("Client binding unavailable")
        with self.writes.local_turn_transaction(agent, write=write) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Client inbox requires the current writable home")
            binding = paired_binding(
                conn, scope, cascade_id=cascade_id, allow_current=allow_current
            )
            yield agent, conn, binding

    async def check(self, scope: ClientScope) -> None:
        def read() -> None:
            with self._scoped(scope, write=False):
                pass

        await asyncio.to_thread(read)

    async def pull(
        self, scope: ClientScope, cascade_id: str, *, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        def read() -> tuple[list[HostInboundFact], int, bool]:
            with self._scoped(scope, write=False, cascade_id=cascade_id) as (agent, conn, _):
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
                cutoff = _steer_cutoff(conn)
                return facts, cutoff, _has_withheld_queue(conn, cutoff)

        if not 0 <= after_id <= MAX_SEQ or not 1 <= limit <= 100:
            raise ValueError("Invalid client inbox page")
        facts, cutoff, withheld = await asyncio.to_thread(read)
        if not facts and not withheld:
            return []
        agent = UUID(scope.agent_uuid)
        if withheld:
            if await self._queue_held(agent, scope.binding_id):
                facts = [fact for fact in facts if fact.receipt.inbox_id <= cutoff]
                self.held.add(agent)
            else:
                self.held.discard(agent)
        else:
            self.held.discard(agent)
        return [_render(fact, self.sender_lookup) for fact in facts]

    async def ack(
        self, scope: ClientScope, cascade_id: str, inbox_id: int, *, native_key: str | None = None
    ) -> Mapping[str, object]:
        def commit() -> Mapping[str, object]:
            with self._scoped(scope, write=True, cascade_id=cascade_id) as (agent, conn, _):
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
                if native_key is not None:
                    if re.fullmatch(r"[a-f0-9]{32}", native_key) is None:
                        raise ValueError("Invalid Antigravity admission ID")
                    _ = conn.execute(
                        "INSERT INTO host_client_admission VALUES (?,?)", (inbox_id, native_key)
                    )
                return {"acked": 1, "already_acked": False}

        result = await asyncio.to_thread(commit)
        self.changed.set()
        return result

    async def publish(
        self,
        scope: ClientScope,
        cascade_id: str | None,
        content: str,
        *,
        operation_key: str | None,
        suggestions: tuple[str, ...],
        inbox_id: int | None,
        native_key: str | None,
    ) -> Mapping[str, object]:
        def commit() -> Mapping[str, object]:
            with self._scoped(scope, write=True, cascade_id=cascade_id, allow_current=True) as (
                agent,
                conn,
                binding,
            ):
                operation = operation_key
                if operation is None:
                    mint = self.hub.mint_secret
                    if mint is None:
                        raise ValueError("Publication requires an operation key")
                    operation = mint()
                _ = OperationKey(operation)
                if inbox_id is not None and read_inbound_fact(conn, agent, inbox_id) is None:
                    raise ValueError("Publication inbox reference is unavailable")
                stored = publish_explicit(
                    conn,
                    binding,
                    operation=operation,
                    content=content,
                    suggestions=suggestions,
                    inbox_id=inbox_id,
                    now=self.hub.clock(),
                    native_key=native_key,
                )
                return {
                    "agent_uuid": str(agent),
                    "display_id": stored.id,
                    "publication_id": stored.id,
                    "content": stored.content,
                    "suggestions": list(stored.suggestions),
                    "created_at": stored.created_at.isoformat(),
                }

        response = await asyncio.to_thread(commit)
        if self.notify is not None:
            self.notify(UUID(scope.agent_uuid))
        return response

    def publish_record_finals(self, agent: UUID) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, state):
            binding = read_client_binding(conn)
            if binding is None or not state.writable:
                return
            for anchor in anchored_replies(conn, binding):
                if anchor.content is not None:
                    _ = finalize(
                        conn,
                        anchor,
                        self.hub.clock(),
                        key=f"client-final:{anchor.key}",
                        content=anchor.content,
                    )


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
            fact.delivery,
        )
    )


def _steer_cutoff(conn: Connection) -> int:
    row = object_of(
        conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM host_inbox WHERE delivery = ?",
            (InboxDelivery.STEER.value,),
        ).fetchone
    )
    match row:
        case (int() as cutoff,):
            return cutoff
        case _:
            raise ValueError("Malformed client inbox delivery")


def _has_withheld_queue(conn: Connection, cutoff: int) -> bool:
    return (
        conn.execute(
            """
            SELECT 1 FROM host_inbox AS inbox
            WHERE inbox.delivery = ? AND inbox.id > ?
              AND NOT EXISTS (
                SELECT 1 FROM host_client_inbox_ack AS ack WHERE ack.inbox_id = inbox.id
              )
            LIMIT 1
            """,
            (InboxDelivery.QUEUE.value, cutoff),
        ).fetchone()
        is not None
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
        "delivery": fact.delivery.value,
    }
