"""Pure v3-to-v4 conversion rules for Timeline v4 offline migration."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import HOST_SCHEDULE_PREFIX
from base.api_contracts.conversation.quote import HostChatQuote
from base.api_contracts.conversation.timeline_v4 import (
    TOP_LEVEL_TIMELINE_KINDS,
    TimelineBodyState,
    TimelineItemKind,
    TimelineItemMeta,
    TimelineItemStatus,
)
from base.api_contracts.harness.values import AttachmentInfo
from base.api_contracts.runtime_event import ImageDimensions, SdkCall, TimelineUploadFile
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.domain.timeline.v4_migration_types import (
    MAX_QUOTE_ID_LEN,
    InboxRow,
    MigrationCounts,
    MigrationError,
    ProjectedItemContext,
    StagedItem,
    norm_utc,
)

TURN_STATUSES: Final[Mapping[str, TimelineItemStatus]] = {
    "completed": TimelineItemStatus.COMPLETED,
    "failed": TimelineItemStatus.FAILED,
    "interrupted": TimelineItemStatus.INTERRUPTED,
}
_TOOL_CALL_PREFIXES: Final[tuple[str, ...]] = ("agent_code:", "tool_call:")
_TOOL_OUTPUT_PREFIXES: Final[tuple[str, ...]] = ("code_output:", "tool_call_output:")


@dataclass(frozen=True, slots=True)
class ToolPairingState:
    calls_by_suffix: tuple[tuple[str, str], ...] = ()
    last_tool_call: str | None = None

    def find_suffix(self, suffix: str) -> str | None:
        for key, value in self.calls_by_suffix:
            if key == suffix:
                return value
        return None

    def record_call(self, suffix: str | None, item_id: str) -> ToolPairingState:
        entries = self.calls_by_suffix
        if suffix is not None:
            entries = (*((k, v) for k, v in entries if k != suffix), (suffix, item_id))
        return ToolPairingState(calls_by_suffix=entries, last_tool_call=item_id)


def _strip_prefix(value: str, prefixes: tuple[str, ...]) -> str | None:
    for prefix in prefixes:
        if value.startswith(prefix):
            return value[len(prefix) :]
    return None


def _string_tuple(raw: object) -> tuple[str, ...] | None:
    if not is_object_list(raw):
        return None
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str):
            return None
        out.append(entry)
    return tuple(out)


def parse_json_dict(raw: str | None, label: str) -> dict[str, object] | None:
    if raw is None or raw == "":
        return None
    try:
        parsed = object_of(json.loads, raw)
    except json.JSONDecodeError as exc:
        raise MigrationError(f"Malformed JSON in {label}: {exc}") from exc
    if not is_object_dict(parsed):
        raise MigrationError(f"Expected JSON object in {label}")
    return parsed


def map_legacy_kind(
    raw_kind: str,
    *,
    source: str | None,
    turn_harness: Harness | None,
) -> tuple[TimelineItemKind, str | None, Harness | None] | None:
    """Map a v3 item kind to `(kind, note_type, note_harness)`, or `None` to drop."""
    if raw_kind == "system_prompt":
        return None
    if raw_kind in ("inbound_chat", "user_message"):
        return TimelineItemKind.USER_MESSAGE, None, None
    if raw_kind in ("agent_chat", "assistant_message"):
        return TimelineItemKind.ASSISTANT_MESSAGE, None, None
    if raw_kind in ("agent_reasoning", "reasoning"):
        return TimelineItemKind.REASONING, None, None
    if raw_kind in ("agent_code", "tool_call"):
        return TimelineItemKind.TOOL_CALL, None, None
    if raw_kind in ("code_output", "tool_call_output"):
        return TimelineItemKind.TOOL_CALL_OUTPUT, None, None
    if raw_kind == "attach":
        return TimelineItemKind.SYSTEM_NOTE, "attach", Harness.MEIVA
    if raw_kind == "inbound_compact_summary":
        return TimelineItemKind.SYSTEM_NOTE, "compact_summary", turn_harness or Harness.MEIVA
    if raw_kind == "inbound_compact_request":
        return TimelineItemKind.SYSTEM_NOTE, "compact_request", Harness.MEIVA
    if raw_kind in ("system_marker", "system_note"):
        if source == "background_task" and turn_harness in (Harness.MEIVA, Harness.CLAUDE_CODE):
            return TimelineItemKind.SYSTEM_NOTE, "background_task", turn_harness
        return TimelineItemKind.SYSTEM_NOTE, "platform_notice", None
    raise MigrationError(f"Unknown legacy timeline item kind: {raw_kind!r}")


def classify_inbox(
    row: InboxRow,
) -> tuple[TimelineItemKind, str | None, Harness | None, str]:
    """Return `(kind, note_type, note_harness, source)` for a `host_inbox` row."""
    if row.kind == "quota_warning":
        return TimelineItemKind.SYSTEM_NOTE, "platform_notice", None, "quota_warning"
    if row.kind == "harness_handoff":
        return TimelineItemKind.SYSTEM_NOTE, "platform_notice", None, "system:harness_switch"
    if row.kind in ("attach", "compact_summary", "compact_request"):
        return TimelineItemKind.SYSTEM_NOTE, row.kind, Harness.MEIVA, row.kind

    principal = row.principal
    if principal == "user" or principal.startswith("user:"):
        payload = parse_json_dict(row.payload_json, f"host_inbox[{row.inbox_id}].payload_json")
        if payload is not None and payload.get("source") == "reply":
            return TimelineItemKind.SYSTEM_NOTE, "question_answer", None, "reply"
        return TimelineItemKind.USER_MESSAGE, None, None, "user"
    if principal.startswith(("agent:", "external:")):
        return TimelineItemKind.SYSTEM_NOTE, "peer_message", None, principal
    if principal in ("system", "host", "schedule") or principal.startswith(
        ("system:", "schedule:", HOST_SCHEDULE_PREFIX, "node:")
    ):
        return TimelineItemKind.SYSTEM_NOTE, "platform_notice", None, principal
    raise MigrationError(f"Unrecognized host_inbox principal={principal!r} kind={row.kind!r}")


def _extract_media_meta(raw: Mapping[str, object]) -> dict[str, object]:
    fields: dict[str, object] = {}
    if (images := _string_tuple(raw.get("images"))) is not None:
        fields["images"] = images
    if is_object_list(raw_dims := raw.get("image_dimensions")):
        fields["image_dimensions"] = tuple(
            None if item is None else ImageDimensions.model_validate(item) for item in raw_dims
        )
    if (captions := _string_tuple(raw.get("image_captions"))) is not None:
        fields["image_captions"] = captions
    if is_object_list(raw_files := raw.get("files")):
        fields["files"] = tuple(TimelineUploadFile.model_validate(item) for item in raw_files)
    if is_object_list(raw_attachments := raw.get("attachments")):
        fields["attachments"] = tuple(
            AttachmentInfo.model_validate_json(json.dumps(item)) for item in raw_attachments
        )
    return fields


def _extract_trace_meta(raw: Mapping[str, object]) -> dict[str, object]:
    fields: dict[str, object] = {}
    if is_object_dict(raw_quote := raw.get("quote")):
        fields["quote"] = HostChatQuote.model_validate(raw_quote)
    if is_object_list(raw_sdk := raw.get("sdk_calls")):
        fields["sdk_calls"] = tuple(SdkCall.model_validate(item) for item in raw_sdk)
    raw_tokens = raw.get("reasoning_tokens")
    if type(raw_tokens) is int and raw_tokens >= 0:
        fields["reasoning_tokens"] = raw_tokens
    raw_send_id = raw.get("browser_send_id")
    if isinstance(raw_send_id, str) and raw_send_id:
        fields["browser_send_id"] = raw_send_id
    return fields


def build_item_meta(raw: Mapping[str, object], *, extra: Mapping[str, object]) -> TimelineItemMeta:
    fields: dict[str, object] = {**extra, **_extract_media_meta(raw), **_extract_trace_meta(raw)}
    return TimelineItemMeta.model_validate(fields)


def _pair_tool_item(
    kind: TimelineItemKind,
    orig_id_str: str,
    context: ProjectedItemContext,
    pairing: ToolPairingState,
) -> tuple[str | None, ToolPairingState, tuple[tuple[str, dict[str, object]], ...], bool]:
    if kind is TimelineItemKind.TOOL_CALL:
        next_state = pairing.record_call(
            _strip_prefix(orig_id_str, _TOOL_CALL_PREFIXES), context.item_id
        )
        return None, next_state, (), False
    if kind is not TimelineItemKind.TOOL_CALL_OUTPUT:
        return None, pairing, (), False
    suffix = _strip_prefix(orig_id_str, _TOOL_OUTPUT_PREFIXES)
    matched = None if suffix is None else pairing.find_suffix(suffix)
    if matched is not None:
        return matched, pairing, (), False
    if pairing.last_tool_call is not None:
        return pairing.last_tool_call, pairing, (), False
    event: tuple[str, dict[str, object]] = (
        "orphan_tool_call_output",
        {"item_id": context.item_id, "legacy_ref": context.legacy_ref},
    )
    return None, pairing, (event,), True


def _projected_meta_extras(
    kind: TimelineItemKind, source: str | None, context: ProjectedItemContext
) -> dict[str, object]:
    extra: dict[str, object] = {"legacy_ref": context.legacy_ref}
    if context.turn_harness is not None:
        extra["harness"] = context.turn_harness
    if context.session_id is not None:
        extra["session_id"] = context.session_id
    if context.provider_turn_id is not None:
        extra["provider_turn_id"] = context.provider_turn_id
    if kind is TimelineItemKind.TOOL_CALL and source is not None:
        extra["tool_name"] = source
    return extra


def _opt_ts(raw_item: Mapping[str, object], key: str) -> str | None:
    value = raw_item.get(key)
    return norm_utc(value if isinstance(value, str) else None)


def convert_projected_item(
    raw_item: Mapping[str, object],
    context: ProjectedItemContext,
    pairing: ToolPairingState,
) -> tuple[StagedItem | None, ToolPairingState, tuple[tuple[str, dict[str, object]], ...], bool]:
    """Convert one v3 projected item into `(item_or_none, next_pairing, events, is_orphan)`."""
    raw_kind = raw_item.get("kind")
    if not isinstance(raw_kind, str):
        raise MigrationError(f"Projected item {context.legacy_ref!r} missing string kind")
    raw_source = raw_item.get("source")
    source = raw_source if isinstance(raw_source, str) else None
    mapped = map_legacy_kind(raw_kind, source=source, turn_harness=context.turn_harness)
    if mapped is None:
        drop_ev: tuple[str, dict[str, object]] = (
            "dropped_system_prompt",
            {"legacy_ref": context.legacy_ref, "turn_id": context.turn_id},
        )
        return None, pairing, (drop_ev,), False
    kind, note_type, note_harness = mapped
    payload = raw_item.get("payload")
    if not isinstance(payload, str):
        raise MigrationError(f"Projected item {context.legacy_ref!r} missing string payload")
    raw_uf = raw_item.get("user_facing")
    user_facing = raw_uf if isinstance(raw_uf, bool) else kind in TOP_LEVEL_TIMELINE_KINDS
    raw_st = raw_item.get("show_timestamp")
    orig_id = raw_item.get("item_id")
    parent_id, next_pairing, events, is_orphan = _pair_tool_item(
        kind, orig_id if isinstance(orig_id, str) else context.legacy_ref, context, pairing
    )
    extra = _projected_meta_extras(kind, source, context)
    if kind is TimelineItemKind.ASSISTANT_MESSAGE:
        if context.item_id.startswith("br:"):
            extra["reply_mode"] = "bridge"
        elif user_facing:
            # Historical v3 visible rows already had visibility prefixes stripped on write.
            extra["reply_mode"] = "naive"
        else:
            extra["reply_mode"] = "prefix"
    staged = StagedItem(
        item_id=context.item_id,
        turn_id=context.turn_id,
        parent_item_id=parent_id,
        kind=kind,
        status=context.status,
        note_type=note_type,
        note_harness=note_harness,
        source=source,
        show_timestamp=raw_st if isinstance(raw_st, bool) else True,
        payload=payload,
        body_state=TimelineBodyState.AVAILABLE,
        created_at=_opt_ts(raw_item, "created_at"),
        started_at=_opt_ts(raw_item, "started_at"),
        ended_at=_opt_ts(raw_item, "ended_at"),
        meta=build_item_meta(raw_item, extra=extra),
    )
    return staged, next_pairing, events, is_orphan


def rewrite_quote_references(
    items: tuple[StagedItem, ...],
    legacy_ref_map: Mapping[str, str],
    counts: MigrationCounts,
) -> tuple[tuple[StagedItem, ...], MigrationCounts, tuple[tuple[str, dict[str, object]], ...]]:
    """Rewrite legacy quote `source_item_id` locators to their new Timeline v4 `item_id`."""
    rewritten: list[StagedItem] = []
    events: list[tuple[str, dict[str, object]]] = []
    remapped = counts.quotes_remapped
    unresolved = counts.quotes_unresolved
    for item in items:
        quote = item.meta.quote
        if quote is None:
            rewritten.append(item)
            continue
        mapped_src = legacy_ref_map.get(quote.source_item_id)
        if mapped_src is not None and len(mapped_src) <= MAX_QUOTE_ID_LEN:
            if mapped_src != quote.source_item_id:
                new_meta = item.meta.model_copy(
                    update={"quote": quote.model_copy(update={"source_item_id": mapped_src})}
                )
                rewritten.append(replace(item, meta=new_meta))
                remapped += 1
                events.append(
                    (
                        "quote_remapped",
                        {"item_id": item.item_id, "old": quote.source_item_id, "new": mapped_src},
                    )
                )
            else:
                rewritten.append(item)
        else:
            rewritten.append(item)
            unresolved += 1
            events.append(
                (
                    "quote_unresolved",
                    {"item_id": item.item_id, "source_item_id": quote.source_item_id},
                )
            )
    return (
        tuple(rewritten),
        replace(counts, quotes_remapped=remapped, quotes_unresolved=unresolved),
        tuple(events),
    )
