"""Inbound message normalization, delivery-turn value types, and reply visibility."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Literal, Protocol
from uuid import UUID

from base.agents.messages.envelope import REPLY_SOURCE, validate_source
from base.agents.messages.inbound import InboundPeer
from base.agents.messages.reply_intent import parse_reply_visibility, resolve_agent_reply
from base.api_contracts.conversation.inbox_kind import DELIVERABLE_INBOX_KINDS, InboxKind
from base.api_contracts.conversation.quote import host_chat_quote
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.runtime_locators import RecordHarness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.system_note import unwrap_system_note
from base.log import logger
from base.packages.skills.names import match_key
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted, Runner
from meiva_meta_harness.agent_host.invocation.hosted_memory import HostedMemory
from meiva_meta_harness.domain.inbox.awaited_reply import AWAITS_REPLY
from meiva_meta_harness.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    InboundRequest,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import (
    HostInboundFact,
    read_inbound_received_times,
)
from meiva_meta_harness.domain.upload_delivery.host_attachments import inbound_attachments

type SenderLookup = Callable[[UUID], tuple[str | None, int | None]]


class TurnResultLike(Protocol):
    @property
    def harness(self) -> RecordHarness | Literal["meiva"]: ...

    @property
    def session_id(self) -> str: ...

    @property
    def provider_turn_id(self) -> str: ...

    def model_dump_json(self) -> str: ...


def _principal_source(principal: OriginPrincipal) -> str:
    if principal == EXTERNAL_MCP_PRINCIPAL:
        return "external_agent:mcp"
    if principal.value.startswith("external:"):
        return f"agent:{principal.value.removeprefix('external:')}"
    return principal.value


def inbound_source(fact: HostInboundFact) -> str:
    """The envelope source the Agent reads this message under."""
    principal = fact.receipt.principal
    key = fact.receipt.operation_key.value
    match fact.kind:
        case InboxKind.USER:
            source = "user"
        case InboxKind.QUESTION_ANSWER:
            source = REPLY_SOURCE
        case InboxKind.PEER:
            source = _principal_source(principal)
        case InboxKind.SCHEDULE if principal.is_host_schedule():
            ident = inbound_schedule_id(key, owner="node")
            source = f"schedule:{ident}" if ident is not None else "system:schedule"
        case InboxKind.SCHEDULE:
            source = principal.value
        case InboxKind.BACKGROUND_TASK:
            source = f"shell:{key.removeprefix('shell-bg-complete:')}"
        case InboxKind.REPLY_VISIBILITY:
            source = "system:reply_visibility"
        case InboxKind.SYSTEM_NOTICE:
            source = "system"
        case InboxKind.HARNESS_HANDOFF:
            source = "system:harness_switch"
        case InboxKind.RETIRED:
            raise ValueError("A retired message type is never delivered")
    validate_source(source)
    return source


def inbound_schedule_id(operation_key: str, *, owner: str) -> str | None:
    # The schedule engine's operation key binds the fire to the principal's scope.
    match operation_key.split(":", 3):
        case ["schedule", scope, ident, _] if (
            scope == owner and ident.isascii() and ident.isdecimal()
        ):
            return ident
        case _:
            return None


def inbound_peer_for(
    source: str, lookup: SenderLookup | None, fact: HostInboundFact
) -> InboundPeer | None:
    if not source.startswith("agent:"):
        return None
    ident = source.removeprefix("agent:")
    label, alias = None, None
    if lookup is not None and not ident.isdecimal():
        try:
            label, alias = lookup(UUID(ident))
        except (OSError, SQLiteError) as error:
            logger.warning("MMHR peer display facts unavailable: {}", type(error).__name__)
    return InboundPeer(
        alias, label, inbound_schedule_id(fact.receipt.operation_key.value, owner=ident)
    )


def inbound_content(fact: HostInboundFact) -> str:
    # Host stop notes already carry the outer tags in their authoritative inbox content.
    return (
        unwrap_system_note(fact.content)
        if fact.receipt.principal.value == "system"
        else fact.content
    )


def is_compact_composer_command(content: str) -> bool:
    stripped = content.strip()
    if not stripped.startswith("/"):
        return False
    name = stripped[1:]
    return bool(name) and not any(part.isspace() for part in name) and match_key(name) == "compact"


def inbound_received_at(conn: Connection, inbox_id: int) -> datetime | None:
    stamp = read_inbound_received_times(conn, (inbox_id,)).get(inbox_id)
    return None if stamp is None else datetime.fromisoformat(stamp)


@dataclass(frozen=True, slots=True)
class PreviousTurn:
    """The agent's last completed projected turn, as a driver sees it."""

    result: TurnResultLike
    reply: str | None = None


@dataclass(frozen=True, slots=True)
class HarnessTurn:
    """One delivery batch: its combined key and the ordered inbox rows it carries."""

    key: str
    members: tuple[HostInboundFact, ...]
    previous: PreviousTurn | None = None
    sender_lookup: SenderLookup | None = None
    opening_notes: tuple[OpeningNote, ...] = ()
    handoff: HostInboundFact | None = None
    hosted_context: HostedMemory | None = None

    def __post_init__(self) -> None:
        if not self.key.strip():
            raise ValueError("A delivered harness turn needs a key")
        if not self.members:
            raise ValueError("A delivered harness turn needs at least one inbox input")

    @property
    def agent(self) -> UUID:
        return self.members[0].receipt.agent

    @property
    def inbound(self) -> HostInboundFact:
        return self.members[0]


class ClientOwnedError(PermissionError): ...


def require_host_runner(hosted: Hosted) -> None:
    if hosted.runner is not Runner.HOST:
        raise ClientOwnedError("The current session is owned by the attached client")


def validate_client_input(request: InboundRequest) -> None:
    payload: object = (
        {} if request.payload_json is None else object_of(json.loads, request.payload_json)
    )
    if (
        request.kind not in DELIVERABLE_INBOX_KINDS
        or not is_object_dict(payload)
        or payload.keys() - {"quote", "attachments", AWAITS_REPLY}
    ):
        raise ValueError("An attached Antigravity session accepts text chat only")
    _ = inbound_attachments(request.payload_json)
    _ = host_chat_quote(request.payload_json)


def public_reply(text: str, mode: Literal["naive", "prefix"]) -> str | None:
    if mode == "prefix":
        body, visible = resolve_agent_reply(text, non_human_wake=False, delivery_mode=mode)
        return body if visible else None
    explicit = parse_reply_visibility(text)
    if explicit is not None:
        body, visible = explicit
        return body if visible else None
    return text if mode == "naive" and text.strip() else None


def public_reply_blocks(blocks: tuple[str, ...], mode: Literal["naive", "prefix"]) -> str | None:
    if mode == "naive":
        return public_reply("\n".join(blocks), mode)
    return (
        "\n".join(body for block in blocks if (body := public_reply(block, mode)) is not None)
        or None
    )
