from __future__ import annotations

from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from base.host.boundary.json_values import is_object_dict
from base.native_process.background_work import BackgroundItem


@dataclass(frozen=True, slots=True)
class AntigravityMedia:
    mime_type: str
    inline_data_base64: str
    display_name: str | None = None

    def to_wire(self) -> dict[str, str]:
        entry: dict[str, str] = {
            "mimeType": self.mime_type,
            "inlineData": self.inline_data_base64,
        }
        if self.display_name:
            entry["displayName"] = self.display_name
        return entry


@dataclass(frozen=True, slots=True)
class AgySubagentInfo:
    external_id: str
    running: bool
    label: str | None = None
    started_at: str | None = None
    last_active_at: str | None = None
    working: bool = False
    has_live_schedule: bool = False
    has_live_background: bool = False
    parent_id: str | None = None
    work: tuple[BackgroundItem, ...] = ()  # what this sub-agent itself started


@dataclass(frozen=True, slots=True)
class AgyConversationState:
    session_id: str
    running: bool
    summary: str | None = None
    step_count: int | None = None
    subagents: tuple[AgySubagentInfo, ...] = ()


class AgyConversationPort(Protocol):
    def get_conversation(self, session_id: str) -> Awaitable[AgyConversationState]: ...

    def list_subagents(self, session_id: str) -> Awaitable[tuple[AgySubagentInfo, ...]]: ...

    def send_user_message(
        self,
        session_id: str,
        text: str,
        *,
        client_message_id: str,
        media: Sequence[AntigravityMedia] = (),
    ) -> Awaitable[dict[str, object]]: ...

    def interrupt_conversation(self, session_id: str) -> Awaitable[bool | None]: ...


def non_empty_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def subagent_role(summary: Mapping[str, object]) -> str | None:
    metadata = summary.get("trajectoryMetadata")
    spec = metadata.get("subagentSpec") if is_object_dict(metadata) else None
    if is_object_dict(spec):
        return non_empty_str(spec.get("role")) or non_empty_str(spec.get("typeName"))
    return None
