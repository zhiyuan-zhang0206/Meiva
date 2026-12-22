"""Pure mappings from live runtime events into Timeline v4 write payloads."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal

from base.agents.messages.envelope import REPLY_SOURCE
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.quote import HostChatQuote
from base.api_contracts.conversation.timeline_v4 import (
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.api_contracts.harness.values import AttachmentInfo, TimelineItem
from base.api_contracts.idempotency import (
    BROWSER_SEND_PREFIX,
    USER_SEND_OPERATION_PREFIX,
    browser_send_id,
)
from base.api_contracts.runtime_event import ImageDimensions, SdkCall, TimelineUploadFile
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite


def normalize_utc_iso(value: str | datetime | None) -> str | None:
    """Normalize a datetime or ISO-8601 string to UTC ISO-8601 text."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            return value.replace(tzinfo=UTC).isoformat()
        return value.astimezone(UTC).isoformat()
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        return parsed.replace(tzinfo=UTC).isoformat()
    return parsed.astimezone(UTC).isoformat()


def _parse_payload(payload_json: str | None) -> dict[str, object]:
    if not payload_json:
        return {}
    parsed = object_of(json.loads, payload_json)
    return parsed if is_object_dict(parsed) else {}


def _inbox_classification(
    kind: InboxKind, principal: str
) -> tuple[TimelineItemKind, str | None, str]:
    """The timeline kind, note type and source of a stored message of this kind."""
    note = TimelineItemKind.SYSTEM_NOTE
    match kind:
        case InboxKind.USER:
            return TimelineItemKind.USER_MESSAGE, None, "user"
        case InboxKind.QUESTION_ANSWER:
            return note, "question_answer", REPLY_SOURCE
        case InboxKind.PEER:
            return note, "peer_message", principal
        case InboxKind.SCHEDULE:
            return note, "scheduled_wake", principal
        case InboxKind.BACKGROUND_TASK:
            return note, "background_task", "background_task"
        case InboxKind.REPLY_VISIBILITY:
            return note, "platform_notice", "reply_visibility"
        case InboxKind.SYSTEM_NOTICE:
            return note, "platform_notice", "system"
        case InboxKind.HARNESS_HANDOFF:
            return note, "platform_notice", "harness_handoff"
        case InboxKind.RETIRED:
            raise ValueError("A retired message type is never stored again")


def _inbox_meta(
    *,
    operation_key: str,
    delivery: InboxDelivery,
    payload: Mapping[str, object],
    sender_label: str | None = None,
    sender_alias: int | None = None,
) -> TimelineItemMeta:
    fields: dict[str, object] = {"delivery": delivery}
    send_id = (
        browser_send_id(
            f"{BROWSER_SEND_PREFIX}{operation_key.removeprefix(USER_SEND_OPERATION_PREFIX)}"
        )
        if operation_key.startswith(USER_SEND_OPERATION_PREFIX)
        else None
    )
    if send_id is not None:
        fields["browser_send_id"] = send_id
    if is_object_dict(raw_quote := payload.get("quote")):
        fields["quote"] = HostChatQuote.model_validate(raw_quote)
    if is_object_list(raw_attachments := payload.get("attachments")):
        fields["attachments"] = tuple(
            AttachmentInfo.model_validate_json(json.dumps(item)) for item in raw_attachments
        )
    if isinstance(raw_origin := payload.get("origin"), str) and raw_origin:
        fields["input_origin"] = raw_origin
    if sender_label:
        fields["input_sender_label"] = sender_label
    if sender_alias is not None and sender_alias > 0:
        fields["input_sender_alias"] = str(sender_alias)
    return TimelineItemMeta.model_validate(fields)


def inbox_item_write(
    *,
    inbox_id: int,
    principal: str,
    operation_key: str,
    kind: InboxKind,
    content: str,
    payload_json: str | None,
    delivery: InboxDelivery,
    received_at: str | None,
    sender_label: str | None = None,
    sender_alias: int | None = None,
) -> TimelineItemWrite:
    """Convert a newly inserted `host_inbox` row into a `TimelineItemWrite`."""
    payload = _parse_payload(payload_json)
    item_kind, note_type, source = _inbox_classification(kind, principal)
    normalized_at = normalize_utc_iso(received_at)
    return TimelineItemWrite(
        item_id=f"inbox:{inbox_id}",
        kind=item_kind,
        status=TimelineItemStatus.PENDING,
        note_type=note_type,
        note_harness=None,
        source=source,
        show_timestamp=normalized_at is not None,
        payload=content,
        created_at=normalized_at,
        inbox_id=inbox_id,
        meta=_inbox_meta(
            operation_key=operation_key,
            delivery=delivery,
            payload=payload,
            sender_label=sender_label,
            sender_alias=sender_alias,
        ),
    )


def _coerce_harness(value: str | Harness | None) -> Harness | None:
    if value is None or isinstance(value, Harness):
        return value
    try:
        return Harness(value)
    except ValueError:
        return None


def _media_meta_fields(item: TimelineItem) -> dict[str, object]:
    fields: dict[str, object] = {}
    if item.images is not None:
        fields["images"] = tuple(item.images)
    if item.image_dimensions is not None:
        fields["image_dimensions"] = tuple(
            None if dim is None else ImageDimensions.model_validate(dim.model_dump(mode="python"))
            for dim in item.image_dimensions
        )
    if item.image_captions is not None:
        fields["image_captions"] = tuple(item.image_captions)
    if item.files is not None:
        fields["files"] = tuple(
            TimelineUploadFile.model_validate(file.model_dump(mode="python")) for file in item.files
        )
    if item.sdk_calls is not None:
        fields["sdk_calls"] = tuple(
            SdkCall.model_validate(call.model_dump(mode="python")) for call in item.sdk_calls
        )
    return fields


def _provenance_meta_fields(
    item: TimelineItem,
    *,
    harness: Harness | None,
    session_id: str | None,
    provider_turn_id: str | None,
    tool_use_id: str | None,
    tool_is_error: bool | None,
    reply_mode: Literal["naive", "prefix", "bridge"] | None = None,
) -> dict[str, object]:
    effective_reply_mode = reply_mode if reply_mode is not None else item.reply_mode
    optional: list[tuple[str, object]] = [
        ("reasoning_tokens", item.reasoning_tokens if (item.reasoning_tokens or -1) >= 0 else None),
        ("browser_send_id", item.browser_send_id or None),
        ("tool_name", item.source if item.kind == "tool_call" and item.source else None),
        ("tool_use_id", tool_use_id or None),
        ("tool_is_error", tool_is_error),
        ("reply_mode", effective_reply_mode),
        ("non_human_wake", item.non_human_wake),
        ("explicit_visibility", item.explicit_visibility),
        ("harness", harness),
        ("session_id", session_id or None),
        ("provider_turn_id", provider_turn_id or None),
    ]
    return {key: value for key, value in optional if value is not None}


def _item_meta_from_timeline_item(
    item: TimelineItem,
    *,
    harness: Harness | None,
    session_id: str | None,
    provider_turn_id: str | None,
    tool_use_id: str | None = None,
    tool_is_error: bool | None = None,
    reply_mode: Literal["naive", "prefix", "bridge"] | None = None,
) -> TimelineItemMeta:
    fields = {
        **_media_meta_fields(item),
        **_provenance_meta_fields(
            item,
            harness=harness,
            session_id=session_id,
            provider_turn_id=provider_turn_id,
            tool_use_id=tool_use_id,
            tool_is_error=tool_is_error,
            reply_mode=reply_mode,
        ),
    }
    return TimelineItemMeta.model_validate(fields)


def timeline_item_write_from_item(
    item: TimelineItem,
    *,
    item_id: str,
    turn_id: str | None = None,
    parent_item_id: str | None = None,
    status: TimelineItemStatus = TimelineItemStatus.COMPLETED,
    harness: Harness | None = None,
    session_id: str | None = None,
    provider_turn_id: str | None = None,
    tool_use_id: str | None = None,
    tool_is_error: bool | None = None,
    body_state: TimelineBodyState = TimelineBodyState.AVAILABLE,
    reply_mode: Literal["naive", "prefix", "bridge"] | None = None,
) -> TimelineItemWrite:
    """Convert a locked-6-kind `TimelineItem` into a `TimelineItemWrite`."""
    kind = TimelineItemKind(item.kind)
    note_type = item.note_type
    note_harness = _coerce_harness(item.note_harness)
    if kind is TimelineItemKind.SYSTEM_NOTE and note_type is None:
        note_type = "platform_notice"
    if kind is not TimelineItemKind.SYSTEM_NOTE:
        note_type = None
        note_harness = None
    if note_type is None:
        note_harness = None
    created_at = normalize_utc_iso(item.created_at)
    started_at = normalize_utc_iso(item.started_at)
    ended_at = normalize_utc_iso(item.ended_at)
    return TimelineItemWrite(
        item_id=item_id,
        turn_id=turn_id,
        parent_item_id=parent_item_id,
        kind=kind,
        status=status,
        note_type=note_type,
        note_harness=note_harness,
        source=item.source,
        show_timestamp=item.show_timestamp,
        payload=item.payload,
        body_state=body_state,
        created_at=created_at,
        started_at=started_at,
        ended_at=ended_at,
        meta=_item_meta_from_timeline_item(
            item,
            harness=harness,
            session_id=session_id,
            provider_turn_id=provider_turn_id,
            tool_use_id=tool_use_id,
            tool_is_error=tool_is_error,
            reply_mode=reply_mode,
        ),
    )


def publication_item_write(
    *,
    item_id: str,
    source_key: str,
    content: str,
    created_at: datetime,
    reply_mode: Literal["naive", "prefix", "bridge"] = "naive",
    suggestions: tuple[str, ...] = (),
    turn_id: str | None = None,
    harness: Harness | None = None,
    session_id: str | None = None,
    provider_turn_id: str | None = None,
    status: TimelineItemStatus = TimelineItemStatus.COMPLETED,
    body_state: TimelineBodyState = TimelineBodyState.AVAILABLE,
    failure_reason: str | None = None,
    failure_detail: str | None = None,
) -> TimelineItemWrite:
    """Build a Timeline v4 write payload for an assistant publication or projected reply."""
    meta_fields: dict[str, object] = {"reply_mode": reply_mode}
    if suggestions:
        meta_fields["suggestions"] = suggestions
    if harness is not None:
        meta_fields["harness"] = harness
    if session_id:
        meta_fields["session_id"] = session_id
    if provider_turn_id:
        meta_fields["provider_turn_id"] = provider_turn_id
    if failure_reason:
        meta_fields["failure_reason"] = failure_reason
    if failure_detail:
        meta_fields["failure_detail"] = failure_detail
    return TimelineItemWrite(
        item_id=item_id,
        turn_id=turn_id,
        kind=TimelineItemKind.ASSISTANT_MESSAGE,
        status=status,
        source=None,
        show_timestamp=True,
        payload=content,
        body_state=body_state,
        created_at=normalize_utc_iso(created_at),
        source_key=source_key,
        meta=TimelineItemMeta.model_validate(meta_fields),
    )


def projection_gap_item_write(
    *,
    gap_key: str,
    harness: str,
    session_id: str | None,
    source_ref: str,
    detail: str,
    observed_at: str,
) -> TimelineItemWrite:
    """Build a diagnostic `system_note` row for a recorded projection gap."""
    parsed_harness = _coerce_harness(harness)
    meta_fields: dict[str, object] = {"gap_key": gap_key, "source_ref": source_ref}
    if parsed_harness is not None:
        meta_fields["harness"] = parsed_harness
    if session_id:
        meta_fields["session_id"] = session_id
    return TimelineItemWrite(
        item_id=f"gap:{gap_key}",
        kind=TimelineItemKind.SYSTEM_NOTE,
        status=TimelineItemStatus.FAILED,
        note_type="platform_notice",
        note_harness=None,
        source="projection_gap",
        show_timestamp=True,
        payload=detail,
        created_at=normalize_utc_iso(observed_at),
        meta=TimelineItemMeta.model_validate(meta_fields),
    )


__all__ = [
    "inbox_item_write",
    "normalize_utc_iso",
    "projection_gap_item_write",
    "publication_item_write",
    "timeline_item_write_from_item",
]
