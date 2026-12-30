"""Optional native task fields in Antigravity's Connect step responses."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.antigravity.wire.app_state import non_empty_str
from base.lm.harness.session.transcript import stamp_of


@dataclass(frozen=True, slots=True)
class TaskDetails:
    id: str
    title: str | None
    description: str | None
    moved_to_background_at: float | None

    @classmethod
    def from_step(cls, entry: Mapping[str, object]) -> TaskDetails | None:
        task = object_field(entry, "taskDetails")
        task_id = non_empty_str(task.get("id"))
        if task_id is None:
            return None
        return cls(
            task_id,
            non_empty_str(task.get("title")),
            non_empty_str(task.get("description")),
            timestamp(task.get("movedToBackgroundAt")),
        )


@dataclass(frozen=True, slots=True)
class StepToolCall:
    id: str | None
    name: str | None
    arguments_json: str | None

    @classmethod
    def from_step(cls, entry: Mapping[str, object]) -> StepToolCall | None:
        tool = object_field(object_field(entry, "metadata"), "toolCall")
        if not tool:
            return None
        return cls(
            non_empty_str(tool.get("id")),
            non_empty_str(tool.get("name")),
            non_empty_str(tool.get("argumentsJson")),
        )


@dataclass(frozen=True, slots=True)
class ScheduleResult:
    mode: str | None
    fire_time: float | None
    outcome: str | None

    @classmethod
    def from_generic(cls, generic: Mapping[str, object]) -> ScheduleResult | None:
        payload = object_field(object_field(generic, "result"), "payload")
        if payload.get("@type") != "type.googleapis.com/exa.cortex.core.tools.Schedule":
            return None
        return cls(
            non_empty_str(payload.get("mode")),
            timestamp(payload.get("fireTime")),
            non_empty_str(payload.get("outcome")),
        )


@dataclass(frozen=True, slots=True)
class AgentMessage:
    sender: str | None
    source_metadata: Mapping[str, object]

    @classmethod
    def from_step(cls, entry: Mapping[str, object]) -> AgentMessage | None:
        message = object_field(object_field(entry, "systemMessage"), "agentMessage")
        if not message:
            return None
        return cls(non_empty_str(message.get("sender")), object_field(message, "sourceMetadata"))


def timestamp(value: object) -> float | None:
    stamp = stamp_of(value)
    return stamp.timestamp() if stamp is not None else None


def object_field(entry: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = entry.get(key)
    return value if is_object_dict(value) else {}


def invoked_subagents(entry: Mapping[str, object]) -> tuple[str, ...]:
    results = object_field(entry, "invokeSubagent").get("results")
    if not is_object_list(results):
        return ()
    return tuple(
        child
        for result in results
        if is_object_dict(result) and (child := non_empty_str(result.get("conversationId")))
    )


def cascade_parent(summary: object) -> str | None:
    if not is_object_dict(summary) or summary.get("killed") is not False:
        return None
    metadata = summary.get("trajectoryMetadata")
    owner = metadata.get("parentConversationId") if is_object_dict(metadata) else None
    return non_empty_str(owner)


@dataclass(frozen=True, slots=True)
class SummaryActivity:
    background_task_count: int
    has_running_subagents: bool
    not_fully_idle: bool


def summary_activity(summary: object) -> SummaryActivity:
    raw = summary if is_object_dict(summary) else {}
    count = raw.get("backgroundTaskCount")
    return SummaryActivity(
        count if type(count) is int and count > 0 else 0,
        raw.get("hasRunningSubagents") is True,
        raw.get("notFullyIdle") is True,
    )
