"""Shared immutable types and normalization helpers for Timeline v3 -> v4 migration."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, Literal, Protocol

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of

MAX_ITEM_ID_LEN: Final[int] = 512
MAX_TURN_ID_LEN: Final[int] = 256
MAX_QUOTE_ID_LEN: Final[int] = 200


class MigrationError(RuntimeError):
    """Raised when a database fails any fail-closed migration precondition or invariant."""


class RecordResolver(Protocol):
    """Optional offline resolver for NULL-body `agent_publications` CLI records."""

    def __call__(
        self,
        *,
        source_key: str,
        runtime_source_key: bytes | None,
        turn_key: str | None,
    ) -> str | None: ...


@dataclass(frozen=True, slots=True)
class AuditEvent:
    event: str
    db_path: str
    detail: dict[str, object]


@dataclass(frozen=True, slots=True)
class MigrationCounts:
    prior_in: int = 0
    prior_out: int = 0
    inbox_in: int = 0
    inbox_out: int = 0
    publications_in: int = 0
    publications_out: int = 0
    unavailable_publications: int = 0
    work_steps_in: int = 0
    work_steps_out: int = 0
    deduped_reply_steps: int = 0
    bridge_in: int = 0
    bridge_out: int = 0
    gaps_in: int = 0
    gaps_out: int = 0
    dropped_system_prompt: int = 0
    null_ordinal_steps: int = 0
    missing_received_at: int = 0
    orphan_tool_outputs: int = 0
    quotes_remapped: int = 0
    quotes_unresolved: int = 0
    total_items: int = 0


@dataclass(frozen=True, slots=True)
class MigrationResult:
    db_path: str
    status: Literal["dry_run_ok", "applied", "already_v4"]
    counts: MigrationCounts
    backup_path: str | None = None
    audit_events: tuple[AuditEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class StagedItem:
    item_id: str
    kind: TimelineItemKind
    status: TimelineItemStatus
    user_facing: bool
    payload: str
    turn_id: str | None = None
    parent_item_id: str | None = None
    note_type: str | None = None
    note_harness: Harness | None = None
    source: str | None = None
    show_timestamp: bool = True
    body_state: TimelineBodyState = TimelineBodyState.AVAILABLE
    created_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    inbox_id: int | None = None
    source_key: str | None = None
    meta: TimelineItemMeta = field(default_factory=TimelineItemMeta)
    old_timeline_seq: int | None = None


@dataclass(frozen=True, slots=True)
class InboxRow:
    inbox_id: int
    operation_id: str
    principal: str
    kind: str
    content: str
    payload_json: str | None
    delivery: str
    received_at: str | None


@dataclass(frozen=True, slots=True)
class PubRow:
    pub_id: int
    source_key: str
    runtime_source_key: bytes | None
    mode: str
    content: str | None
    suggestions_json: str
    created_at: str


@dataclass(frozen=True, slots=True)
class ProjectedItemContext:
    item_id: str
    turn_id: str | None
    status: TimelineItemStatus
    turn_harness: Harness | None
    session_id: str | None
    provider_turn_id: str | None
    legacy_ref: str


def bounded_id(prefix: str, value: str, max_len: int) -> str:
    if len(value) <= max_len:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{prefix}:{digest}"


def norm_utc(raw: str | None) -> str | None:
    if raw is None or raw == "":
        return None
    normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_harness(raw: object) -> Harness | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return Harness(raw)
    except ValueError:
        return None


def parse_suggestions(raw: str, pub_id: int) -> tuple[str, ...] | None:
    try:
        parsed = object_of(json.loads, raw)
    except json.JSONDecodeError as exc:
        raise MigrationError(f"Malformed suggestions JSON on publication {pub_id}: {exc}") from exc
    if not is_object_list(parsed):
        raise MigrationError(f"Publication {pub_id} suggestions must be a list of strings")
    values: list[str] = []
    for entry in parsed:
        if not isinstance(entry, str):
            raise MigrationError(f"Publication {pub_id} suggestions must be a list of strings")
        values.append(entry)
    return tuple(values) if values else None
