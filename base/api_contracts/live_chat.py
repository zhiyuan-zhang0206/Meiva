from __future__ import annotations

from operator import not_
from typing import Annotated, Literal, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .agent_contract import Harness
from .runtime_event import ConfirmedSeq, Seq

type LiveTurnID = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_-]+$")]
type LiveNodeID = Annotated[str, Field(min_length=1, max_length=128)]
type _DisplayText = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
type _RosterHarness = Annotated[str, Field(min_length=1, max_length=64)]
AttachedRunStatus = Literal["running", "idle", "unavailable"]
AgentRunStatus = Literal["running", "idling", "unavailable"]


def agent_run_status_from_attached(status: AttachedRunStatus) -> AgentRunStatus:
    mapped: dict[AttachedRunStatus, AgentRunStatus] = {
        "running": "running",
        "idle": "idling",
        "unavailable": "unavailable",
    }
    try:
        return mapped[status]
    except KeyError:
        raise ValueError(f"Unknown attached run status: {status!r}") from None


def _unset(value: object) -> bool:
    return value is None


def _zero(value: int) -> bool:
    return value == 0


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class LiveSubagent(_Wire):
    source: Literal["platform", "harness"] = "platform"
    agent: UUID7 | None = None
    external_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    alias: ConfirmedSeq | None = None
    label: str | None = None
    status: Literal["running", "idling"]
    harness: _RosterHarness
    node: Annotated[str, Field(min_length=1)]
    model: str | None = None
    started_at: AwareDatetime | None = None
    last_active_at: AwareDatetime | None = None
    display_to_user: bool = False
    active_shells_count: int = Field(default=0, ge=0)
    active_schedules_count: int = Field(default=0, ge=0)
    active_workers_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if (self.source == "platform", self.source == "harness") != (
            self.agent is not None,
            self.external_id is not None,
        ):
            raise ValueError("live subagent identity differs from its source")
        if self.source == "harness" and (self.alias is not None or self.display_to_user):
            raise ValueError("harness subagent cannot carry a platform alias or be user-facing")
        return self


class LiveShell(_Wire):
    task_id: Annotated[str, Field(pattern=r"^(?:shell|harness):[A-Za-z0-9_.:-]{1,128}$")]
    kind: Literal["shell"] = "shell"
    source: Literal["platform", "harness"] = "platform"
    harness: Harness | None = None
    status: Literal["running"] = "running"
    label: str | None = None
    started_at: AwareDatetime | None = None
    inspectable: bool = False
    uptime_seconds: Annotated[int, Field(ge=0)] | None = None
    shell_session_id: Annotated[int, Field(ge=0)] | None = None
    expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if self.source == "platform":
            if self.shell_session_id is None or not self.task_id.startswith("shell:"):
                raise ValueError("platform shell requires shell_session_id and shell: task_id")
            if self.harness is not None:
                raise ValueError("platform shell cannot carry harness provenance")
        elif self.source == "harness":
            if (
                self.shell_session_id is not None
                or self.inspectable
                or not self.task_id.startswith("harness:")
            ):
                raise ValueError("harness shell must use harness: task_id and be non-inspectable")
        return self


class LiveOperations(_Wire):
    submit: bool
    stop: bool
    set_chat_visibility: Literal[True] | None = Field(default=None, exclude_if=_unset)
    advance_chat_seen: Literal[True] | None = Field(default=None, exclude_if=_unset)
    mark_chat_unread: Literal[True] | None = Field(default=None, exclude_if=_unset)
    clear_chat_unread: Literal[True] | None = Field(default=None, exclude_if=_unset)
    attachments: Literal[True] | None = Field(default=None, exclude_if=_unset)
    workspace_files: Literal[True] | None = Field(default=None, exclude_if=_unset)
    activity: Literal[True] | None = Field(default=None, exclude_if=_unset)


class ActiveSchedule(_Wire):
    id: Annotated[int, Field(gt=0, le=2**63 - 1)] | None
    external_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None
    source: Literal["platform", "harness"]
    name: Annotated[str, Field(min_length=1, max_length=1024)]
    status: Literal["scheduled", "running", "stopped", "error"]
    trigger_kind: Literal["at", "cron", "every"]
    cron_expr: Annotated[str, Field(max_length=1024)] | None
    interval_seconds: Annotated[int, Field(gt=0)] | None
    run_at: AwareDatetime | None
    timezone: Annotated[str, Field(max_length=128)] | None
    next_launch_at: AwareDatetime | None

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if (self.source == "platform", self.source == "harness") != (
            self.id is not None,
            self.external_id is not None,
        ):
            raise ValueError("active schedule identity differs from its source")
        return self


class LiveHostModel(_Wire):
    model: _DisplayText
    reasoning_effort: _DisplayText | None


class LiveContextUsage(_Wire):
    used_tokens: Annotated[int, Field(ge=0)]
    window_tokens: Annotated[int, Field(gt=0)] | None = None


class WorkerObservation(_Wire):
    parent: UUID7
    worker: LiveSubagent


MAX_LIVE_FRAME_BYTES = 128 << 10
MAX_LIVE_TEXT_BYTES = 64 << 10
MAX_LIVE_DRAFT_ROWS = 32

DraftWorkKind = Literal["agent_reasoning", "agent_code", "code_output", "agent_chat"]
type DraftItemID = Annotated[str, Field(min_length=1, max_length=256)]
type DraftText = Annotated[str, Field(max_length=MAX_LIVE_TEXT_BYTES)]


class DraftBlock(_Wire):
    id: DraftItemID
    text: DraftText


class DraftWork(_Wire):
    id: DraftItemID
    kind: DraftWorkKind
    text: DraftText
    started_at: AwareDatetime | None
    ended_at: AwareDatetime | None


class ConversationDraft(_Wire):
    turn: LiveTurnID
    blocks: Annotated[tuple[DraftBlock, ...], Field(max_length=MAX_LIVE_DRAFT_ROWS)]
    work: Annotated[tuple[DraftWork, ...], Field(max_length=MAX_LIVE_DRAFT_ROWS)]


class DraftFrame(_Wire):
    kind: Literal["draft"]
    draft: ConversationDraft | None


class SnapshotInvalidated(_Wire):
    kind: Literal["snapshot_invalidated"]
    version: Annotated[int, Field(ge=0, le=(1 << 53) - 1)]


type LiveChatEvent = Annotated[DraftFrame | SnapshotInvalidated, Field(discriminator="kind")]


class ChatViewState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    hidden: bool
    unread: bool
    seen_seq: Seq
    manual_unread_revision: ConfirmedSeq | None


ChatViewAction = Literal[
    "set_chat_visibility", "advance_chat_seen", "mark_chat_unread", "clear_chat_unread"
]


class _ChatViewWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SetChatVisibility(_ChatViewWrite):
    action: Literal["set_chat_visibility"]
    hidden: bool


class AdvanceChatSeen(_ChatViewWrite):
    action: Literal["advance_chat_seen"]
    up_to_seq: ConfirmedSeq


class MarkChatUnread(_ChatViewWrite):
    action: Literal["mark_chat_unread"]


class ClearChatUnread(_ChatViewWrite):
    action: Literal["clear_chat_unread"]
    observed_revision: ConfirmedSeq


type ChatViewWrite = Annotated[
    SetChatVisibility | AdvanceChatSeen | MarkChatUnread | ClearChatUnread,
    Field(discriminator="action"),
]


class LiveAgentParent(_Wire):
    agent: UUID7
    alias: ConfirmedSeq | None = None


class _LiveRosterAgent[RuntimeHarness, Status](_Wire):
    agent: UUID7
    harness: RuntimeHarness
    node: LiveNodeID
    capabilities: LiveOperations
    alias: ConfirmedSeq | None
    label: _DisplayText | None = Field(default=None, exclude_if=_unset)
    status: Status | None = Field(default=None, exclude_if=_unset)
    chat_view: ChatViewState | None = Field(default=None, exclude_if=_unset)
    active_schedules: tuple[ActiveSchedule, ...] | None = Field(default=None, exclude_if=_unset)
    host_model: LiveHostModel | None = Field(default=None, exclude_if=_unset)
    context_usage: LiveContextUsage | None = Field(default=None, exclude_if=_unset)
    subagents: tuple[LiveSubagent, ...] | None = Field(default=None, exclude_if=_unset)
    shells: tuple[LiveShell, ...] | None = Field(default=None, exclude_if=_unset)
    active_shells_count: int = Field(default=0, ge=0, exclude_if=_zero)
    active_workers_count: int | None = Field(default=None, ge=0, exclude_if=_unset)
    parent: LiveAgentParent | None = Field(default=None, exclude_if=_unset)
    kind: Literal["cluster", "external"] | None = Field(default=None, exclude_if=_unset)
    last_seen_at: AwareDatetime | None = Field(default=None, exclude_if=_unset)
    llm_model: _DisplayText | None = Field(default=None, exclude_if=_unset)
    reasoning_effort: _DisplayText | None = Field(default=None, exclude_if=_unset)
    spawned_at: (
        Annotated[AwareDatetime, Field(json_schema_extra={"pattern": r"(?:Z|\+00:00)$"})] | None
    ) = Field(default=None, exclude_if=_unset)

    @model_validator(mode="after")
    def validate_parent(self) -> Self:
        if self.parent is not None and self.parent.agent == self.agent:
            raise ValueError("live agent cannot be its own parent")
        return self


class LiveRosterAgent(_LiveRosterAgent[_RosterHarness, Literal["running", "idling", "online"]]):
    """One visible hosted or external agent in the browser roster."""


class LiveUserAgent(_LiveRosterAgent[Harness, Literal["running", "idling"]]):
    """Hosted activity including the observations used to build the visible roster."""

    alias: ConfirmedSeq | None = None
    worker: LiveSubagent | None = Field(default=None, exclude_if=_unset)
    worker_observations: tuple[WorkerObservation, ...] | None = Field(
        default=None, exclude_if=_unset
    )


class AgentRosterPage[Row](_Wire):
    model_config = ConfigDict(validate_by_name=True, serialize_by_alias=True)

    agents: tuple[Row, ...]
    incomplete: Annotated[
        tuple[Annotated[str, Field(pattern=r"\S")], ...],
        Field(alias="incomplete_nodes", exclude_if=not_),
    ] = ()


class AgentRoster(AgentRosterPage[LiveRosterAgent]):
    """The browser roster and any hosts its read could not reach."""


class ConversationStreamUnavailableError(ConnectionError):
    def __init__(self, status: int) -> None:
        super().__init__("Live Chat stream is unavailable")
        self.status = status
