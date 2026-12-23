from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_liveness import AgentLivenessState, derive_state
from base.api_contracts.runtime_event import ConfirmedSeq, Seq, UnavailableHosts

type LiveTurnID = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_-]+$")]
type LiveNodeID = Annotated[str, Field(min_length=1, max_length=128)]
type _DisplayText = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
type _RosterHarness = Annotated[str, Field(min_length=1, max_length=64)]


def _unset(value: object) -> bool:
    return value is None


def _zero(value: int) -> bool:
    return value == 0


def _check_liveness_counts(
    *,
    active: bool | None,
    active_descendants_count: int | None,
    active_hidden_descendants_count: int | None,
) -> None:
    if active is False and (active_descendants_count or 0) > 0:
        raise ValueError("agent with active descendants must also be active")
    if (
        active_descendants_count is not None
        and active_hidden_descendants_count is not None
        and active_hidden_descendants_count > active_descendants_count
    ):
        raise ValueError("active_hidden_descendants_count cannot exceed active_descendants_count")


def _check_liveness_label(
    liveness: AgentLivenessState,
    *,
    working: bool | None,
    active: bool | None,
    active_descendants_count: int | None,
) -> None:
    if liveness == "unavailable":
        return
    if working is not None and active is not None:
        if liveness != derive_state(reachable=True, working=working, active=active):
            raise ValueError("liveness does not match working and active flags")
        return
    has_active_descendants = bool(active_descendants_count)
    contradictions: dict[AgentLivenessState, bool] = {
        "working": working is False,
        "active": working is True or active is False,
        "idle": working is True or active is True or has_active_descendants,
    }
    if contradictions[liveness]:
        raise ValueError(f"{liveness} liveness contradicts active or working flags")


def _validate_liveness_fields(
    *,
    working: bool | None,
    active: bool | None,
    liveness: AgentLivenessState | None,
    active_descendants_count: int | None,
    active_hidden_descendants_count: int | None,
) -> None:
    if working is True and active is False:
        raise ValueError("working agent must also be active")
    _check_liveness_counts(
        active=active,
        active_descendants_count=active_descendants_count,
        active_hidden_descendants_count=active_hidden_descendants_count,
    )
    if liveness is not None:
        _check_liveness_label(
            liveness,
            working=working,
            active=active,
            active_descendants_count=active_descendants_count,
        )


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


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


class LiveDescendant(_Wire):
    """Anything working below an Agent: another Agent, or a harness's own sub-agent."""

    source: Literal["platform", "harness"] = "platform"
    agent: UUID7 | None = None
    external_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    alias: ConfirmedSeq | None = None
    # The identity (Agent UUID or `external_id`) of the descendant above it in the same list;
    # None when it is directly below the row's Agent.
    parent_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    label: str | None = None
    status: Literal["running", "idling"]
    harness: _RosterHarness
    node: Annotated[str, Field(min_length=1)]
    model: str | None = None
    started_at: AwareDatetime | None = None
    last_active_at: AwareDatetime | None = None
    display_to_user: bool = False
    # What it started itself. The counts add those of the hidden descendants below it.
    shells: tuple[LiveShell, ...] | None = Field(default=None, exclude_if=_unset)
    active_schedules: tuple[ActiveSchedule, ...] | None = Field(default=None, exclude_if=_unset)
    active_shells_count: int = Field(default=0, ge=0)
    active_schedules_count: int = Field(default=0, ge=0)
    working: bool | None = Field(default=None, exclude_if=_unset)
    active: bool | None = Field(default=None, exclude_if=_unset)
    liveness: AgentLivenessState | None = Field(default=None, exclude_if=_unset)
    has_live_background: bool | None = Field(default=None, exclude_if=_unset)
    active_descendants_count: int | None = Field(default=None, ge=0, exclude_if=_unset)
    active_hidden_descendants_count: int | None = Field(default=None, ge=0, exclude_if=_unset)

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if (self.source == "platform", self.source == "harness") != (
            self.agent is not None,
            self.external_id is not None,
        ):
            raise ValueError("live descendant identity differs from its source")
        if self.source == "harness" and (self.alias is not None or self.display_to_user):
            raise ValueError("harness descendant cannot carry a platform alias or be user-facing")
        _validate_liveness_fields(
            working=self.working,
            active=self.active,
            liveness=self.liveness,
            active_descendants_count=self.active_descendants_count,
            active_hidden_descendants_count=self.active_hidden_descendants_count,
        )
        return self


class LiveOperations(_Wire):
    stop: bool
    attachments: Literal[True] | None = Field(default=None, exclude_if=_unset)
    workspace_files: Literal[True] | None = Field(default=None, exclude_if=_unset)


class LiveHostModel(_Wire):
    model: _DisplayText
    reasoning_effort: _DisplayText | None


class LiveContextUsage(_Wire):
    used_tokens: Annotated[int, Field(ge=0)]
    window_tokens: Annotated[int, Field(gt=0)] | None = None


class WorkerObservation(_Wire):
    parent: UUID7
    worker: LiveDescendant


MAX_LIVE_FRAME_BYTES = 128 << 10
MAX_LIVE_TEXT_BYTES = 64 << 10


class ChatViewState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    hidden: bool
    unread: bool
    seen_seq: Seq
    manual_unread_revision: ConfirmedSeq | None
    # Reading does not end it, so it stays apart from `unread`; only an answer or a close does.
    has_open_question: bool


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
    descendants: tuple[LiveDescendant, ...] | None = Field(default=None, exclude_if=_unset)
    shells: tuple[LiveShell, ...] | None = Field(default=None, exclude_if=_unset)
    active_shells_count: int = Field(default=0, ge=0, exclude_if=_zero)
    active_schedules_count: int = Field(default=0, ge=0, exclude_if=_zero)
    working: bool | None = Field(default=None, exclude_if=_unset)
    active: bool | None = Field(default=None, exclude_if=_unset)
    liveness: AgentLivenessState | None = Field(default=None, exclude_if=_unset)
    active_descendants_count: int | None = Field(default=None, ge=0, exclude_if=_unset)
    active_hidden_descendants_count: int | None = Field(default=None, ge=0, exclude_if=_unset)
    parent: LiveAgentParent | None = Field(default=None, exclude_if=_unset)
    kind: Literal["cluster", "external"] | None = Field(default=None, exclude_if=_unset)
    last_seen_at: AwareDatetime | None = Field(default=None, exclude_if=_unset)
    llm_model: _DisplayText | None = Field(default=None, exclude_if=_unset)
    reasoning_effort: _DisplayText | None = Field(default=None, exclude_if=_unset)
    spawned_at: (
        Annotated[AwareDatetime, Field(json_schema_extra={"pattern": r"(?:Z|\+00:00)$"})] | None
    ) = Field(default=None, exclude_if=_unset)
    # The Host of a move that is committed and not finished: finish it or cancel it.
    moving_to: LiveNodeID | None = Field(default=None, exclude_if=_unset)
    # The Agent the user nested this one under, also while that link is on a cycle and ignored.
    nested_under: UUID7 | None = Field(default=None, exclude_if=_unset)

    @model_validator(mode="after")
    def validate_parent(self) -> Self:
        if self.parent is not None and self.parent.agent == self.agent:
            raise ValueError("live agent cannot be its own parent")
        _validate_liveness_fields(
            working=self.working,
            active=self.active,
            liveness=self.liveness,
            active_descendants_count=self.active_descendants_count,
            active_hidden_descendants_count=self.active_hidden_descendants_count,
        )
        return self


class LiveRosterAgent(_LiveRosterAgent[_RosterHarness, Literal["running", "idling"]]):
    """One visible hosted or external agent in the browser roster."""


class LiveUserAgent(_LiveRosterAgent[Harness, Literal["running", "idling"]]):
    """Hosted activity including the observations used to build the visible roster."""

    alias: ConfirmedSeq | None = None
    has_live_background: bool | None = Field(default=None, exclude_if=_unset)
    worker: LiveDescendant | None = Field(default=None, exclude_if=_unset)
    worker_observations: tuple[WorkerObservation, ...] | None = Field(
        default=None, exclude_if=_unset
    )


class AgentRosterPage[Row](_Wire):
    agents: tuple[Row, ...]
    unavailable_hosts: UnavailableHosts


class AgentRoster(AgentRosterPage[LiveRosterAgent]):
    """The browser roster and any hosts its read could not reach."""


class ConversationStreamUnavailableError(ConnectionError):
    def __init__(self, status: int) -> None:
        super().__init__("Live Chat stream is unavailable")
        self.status = status
