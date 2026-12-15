from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_MAX_RECENT_IDS: Final[int] = 200
_MAX_PENDING_PROMPTS: Final[int] = 50


def _bounded_append(items: tuple[str, ...], value: str) -> tuple[str, ...]:
    if value in items:
        return items
    updated = (*items, value)
    return updated[-_MAX_RECENT_IDS:]


def _bounded_append_int(items: tuple[int, ...], value: int) -> tuple[int, ...]:
    if value in items:
        return items
    updated = (*items, value)
    return updated[-_MAX_RECENT_IDS:]


def _opt_int(raw: Mapping[str, object], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"BridgeState field {key!r} must be an int or null")
    return value


def _req_int(raw: Mapping[str, object], key: str, default: int = 0) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"BridgeState field {key!r} must be an int")
    return value


def _opt_str(raw: Mapping[str, object], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"BridgeState field {key!r} must be a string or null")
    return value


def _int_tuple(raw: Mapping[str, object], key: str) -> tuple[int, ...]:
    value = raw.get(key, [])
    if not is_object_list(value):
        raise TypeError(f"BridgeState field {key!r} must be a list")
    out: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypeError(f"BridgeState field {key!r} entries must be ints")
        out.append(item)
    return tuple(out[-_MAX_RECENT_IDS:])


def _str_tuple(raw: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not is_object_list(value):
        raise TypeError(f"BridgeState field {key!r} must be a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TypeError(f"BridgeState field {key!r} entries must be strings")
        out.append(item)
    return tuple(out[-_MAX_RECENT_IDS:])


def _pending_prompts_tuple(raw: Mapping[str, object], key: str) -> tuple[tuple[int, str], ...]:
    value = raw.get(key, [])
    if not is_object_list(value):
        raise TypeError(f"BridgeState field {key!r} must be a list")
    out: list[tuple[int, str]] = []
    for item in value:
        if not is_object_list(item) or len(item) != 2:
            raise TypeError(f"BridgeState field {key!r} entries must be [int, str] pairs")
        raw_id, raw_prompt = item[0], item[1]
        if (
            isinstance(raw_id, bool)
            or not isinstance(raw_id, int)
            or not isinstance(raw_prompt, str)
        ):
            raise TypeError(f"BridgeState field {key!r} entries must be [int, str] pairs")
        out.append((raw_id, raw_prompt))
    return tuple(out[-_MAX_PENDING_PROMPTS:])


@dataclass(frozen=True, slots=True)
class BridgeState:
    provider: str = "antigravity"
    agent_alias: int | None = None
    agent_uuid: str | None = None
    session_id: str | None = None
    last_sse_event_id: int = 0
    last_acked_inbox_id: int = 0
    processed_inbox_ids: tuple[int, ...] = ()
    transcript_path: str | None = None
    transcript_offset: int = 0
    transcript_inode: int | None = None
    active_turn_key: str | None = None
    active_inbox_id: int | None = None
    turn_counter: int = 0
    displayed_operation_keys: tuple[str, ...] = ()
    turn_used_display_tool: bool = False
    active_turn_started: bool = False
    pending_inbox_prompts: tuple[tuple[int, str], ...] = ()

    def with_processed_inbox(self, inbox_id: int) -> BridgeState:
        return replace(
            self,
            last_acked_inbox_id=max(self.last_acked_inbox_id, inbox_id),
            processed_inbox_ids=_bounded_append_int(self.processed_inbox_ids, inbox_id),
        )

    def with_displayed_reply(self, operation_key: str) -> BridgeState:
        return replace(
            self,
            displayed_operation_keys=_bounded_append(self.displayed_operation_keys, operation_key),
        )

    def with_pending_prompt(self, inbox_id: int, prompt: str) -> BridgeState:
        filtered = [entry for entry in self.pending_inbox_prompts if entry[0] != inbox_id]
        filtered.append((inbox_id, prompt))
        return replace(self, pending_inbox_prompts=tuple(filtered[-_MAX_PENDING_PROMPTS:]))

    def without_pending_prompts(self, inbox_ids: Sequence[int]) -> BridgeState:
        if not inbox_ids or not self.pending_inbox_prompts:
            return self
        drop = set(inbox_ids)
        kept = tuple(entry for entry in self.pending_inbox_prompts if entry[0] not in drop)
        if kept == self.pending_inbox_prompts:
            return self
        return replace(self, pending_inbox_prompts=kept)

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "agent_alias": self.agent_alias,
            "agent_uuid": self.agent_uuid,
            "session_id": self.session_id,
            "last_sse_event_id": self.last_sse_event_id,
            "last_acked_inbox_id": self.last_acked_inbox_id,
            "processed_inbox_ids": list(self.processed_inbox_ids),
            "transcript_path": self.transcript_path,
            "transcript_offset": self.transcript_offset,
            "transcript_inode": self.transcript_inode,
            "active_turn_key": self.active_turn_key,
            "active_inbox_id": self.active_inbox_id,
            "turn_counter": self.turn_counter,
            "displayed_operation_keys": list(self.displayed_operation_keys),
            "turn_used_display_tool": self.turn_used_display_tool,
            "active_turn_started": self.active_turn_started,
            "pending_inbox_prompts": [
                [inbox_id, prompt] for inbox_id, prompt in self.pending_inbox_prompts
            ],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> BridgeState:
        used_display = raw.get("turn_used_display_tool", False)
        if not isinstance(used_display, bool):
            raise TypeError("BridgeState field 'turn_used_display_tool' must be a bool")
        turn_started = raw.get("active_turn_started", False)
        if not isinstance(turn_started, bool):
            raise TypeError("BridgeState field 'active_turn_started' must be a bool")
        provider_raw = raw.get("provider", "antigravity")
        if not isinstance(provider_raw, str) or not provider_raw:
            raise TypeError("BridgeState field 'provider' must be a non-empty string")
        return cls(
            provider=provider_raw,
            agent_alias=_opt_int(raw, "agent_alias"),
            agent_uuid=_opt_str(raw, "agent_uuid"),
            session_id=_opt_str(raw, "session_id") or _opt_str(raw, "conversation_id"),
            last_sse_event_id=_req_int(raw, "last_sse_event_id", 0),
            last_acked_inbox_id=_req_int(raw, "last_acked_inbox_id", 0),
            processed_inbox_ids=_int_tuple(raw, "processed_inbox_ids"),
            transcript_path=_opt_str(raw, "transcript_path"),
            transcript_offset=_req_int(raw, "transcript_offset", 0),
            transcript_inode=_opt_int(raw, "transcript_inode"),
            active_turn_key=_opt_str(raw, "active_turn_key"),
            active_inbox_id=_opt_int(raw, "active_inbox_id"),
            turn_counter=_req_int(raw, "turn_counter", 0),
            displayed_operation_keys=_str_tuple(raw, "displayed_operation_keys"),
            turn_used_display_tool=used_display,
            active_turn_started=turn_started,
            pending_inbox_prompts=_pending_prompts_tuple(raw, "pending_inbox_prompts"),
        )


@dataclass(slots=True)
class BridgeStateStore:
    state_path: Path

    def load(self) -> BridgeState:
        if not self.state_path.exists():
            return BridgeState()
        parsed = object_of(json.loads, self.state_path.read_text(encoding="utf-8"))
        if not is_object_dict(parsed):
            raise TypeError(f"Expected JSON object in {self.state_path}")
        return BridgeState.from_dict(dict(parsed))

    def save(self, state: BridgeState) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_path.with_name(f".{self.state_path.name}.tmp")
        encoded = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
        _ = tmp_path.write_text(encoded, encoding="utf-8")
        tmp_path.chmod(0o600)
        _ = tmp_path.replace(self.state_path)
