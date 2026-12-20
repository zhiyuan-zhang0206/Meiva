"""Wire contracts of the host self/UI/inbox/question/steps capability.

These contracts are the single source of the external `/mcp` tool schemas and the
host capability service arguments for the calling agent's own identity, label,
inbox, user publications, questions and visible steps.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.conversation.ask import AskBatch, AskQuestion
from base.api_contracts.conversation.inbox_delivery import StrictInboxDelivery
from base.api_contracts.conversation.user_delivery import (
    MAX_AGENT_STEPS,
    StepGoal,
    StepItemIn,
    StepStatus,
    reject_goal_when_clearing,
    validate_steps_goal,
)
from base.api_contracts.external_bridge.wire import AdmissionReceipt
from base.api_contracts.harness.values import (
    ChoiceQuestion,
    NonBlank,
    QuestionOption,
    QuestionSpec,
    QuestionType,
    TextQuestion,
)
from base.api_contracts.host.caller_identity import CallerAgent
from base.api_contracts.runtime_event import MAX_SEQ, LegacyAgentAlias


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


def _missing(value: object) -> bool:
    return value is None


class RegisterAgentQuery(_Strict):
    """MCP `register_agent` asks the host to register one external agent identity."""

    label: Annotated[str, Field(min_length=1, pattern=r"\S")]


class RegisterAgentResult(_Strict):
    alias: LegacyAgentAlias
    uuid: str
    label: str


class SetLabelQuery(_Strict):
    """MCP `set_label` updates the calling agent's own directory label."""

    caller: CallerAgent
    label: str
    binding_id: str | None = None


class SetLabelResult(_Strict):
    agent_alias: LegacyAgentAlias | None
    agent_uuid: str
    label: str | None


class HostInboxMessage(_Strict):
    """One ordinary-host inbox message: sender, text, operation key and quote."""

    id: int
    from_principal: str
    from_alias: LegacyAgentAlias | None
    content: str
    created_at: str | None
    operation_key: str
    delivery: StrictInboxDelivery
    quote: dict[str, object] | None


class ClientInboxMessage(_Strict):
    """One attached-client inbox message rendered for its native transcript."""

    id: int = Field(gt=0)
    operation_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    content: str = Field(min_length=1)
    delivery: StrictInboxDelivery


INBOX_MESSAGE_EVENT_TYPE: Final[str] = "inbox_message"
INBOX_MESSAGE_RECEIVED_EVENT_NAME: Final[str] = "inbox.message_received"
INBOX_MESSAGE_EVENT_NAMES: Final[frozenset[str]] = frozenset(
    {INBOX_MESSAGE_EVENT_TYPE, INBOX_MESSAGE_RECEIVED_EVENT_NAME}
)


def canonical_agent_uuid(value: str) -> str:
    return str(UUID(value.strip()))


type ProvisionedAgentUuid = Annotated[
    str,
    Field(min_length=1, description="External agent UUID provisioned for this conversation."),
    AfterValidator(canonical_agent_uuid),
]


class InboxMessageEventTarget(_Strict):
    """The `arguments` of an `inbox.message_received` subscription."""

    agent_uuid: ProvisionedAgentUuid


class InboxMessageEvent(_Strict):
    """The `inbox.message_received` webhook event payload."""

    inbox_id: Annotated[int, Field(gt=0, le=MAX_SEQ)]
    agent_uuid: ProvisionedAgentUuid
    agent_alias: LegacyAgentAlias | None = None
    from_principal: Annotated[str, Field(min_length=1)]
    from_alias: LegacyAgentAlias | None = None
    content: str
    created_at: Annotated[str, Field(min_length=1)]
    delivery: StrictInboxDelivery = Field(
        description=(
            "A steer row asks the client to process all pending rows in arrival order at its "
            "next tool boundary; queue rows wait for its turn's end. An idle agent starts one "
            "turn with its pending queue."
        )
    )


type InboxMessageRow = HostInboxMessage | ClientInboxMessage


class GetInboxQuery(_Strict):
    """MCP `get_inbox` reads the caller's inbox, optionally scoped to a paired client."""

    caller: CallerAgent
    binding_id: str | None = None
    cascade_id: str | None = None
    unread_only: bool = True
    after_id: int = 0
    limit: int = 50


class InboxPageResult(_Strict):
    agent_uuid: str
    messages: list[InboxMessageRow]


class AckInboxQuery(_Strict):
    """MCP `ack_inbox` acknowledges inbox ids for the calling agent."""

    caller: CallerAgent
    binding_id: str | None = None
    cascade_id: str | None = None
    inbox_ids: list[int]
    receipt: AdmissionReceipt | None = None


class InboxAckResult(_Strict):
    agent_uuid: str
    acked: int
    already_acked: bool | None = Field(default=None, exclude_if=_missing)


class DisplayToUserQuery(_Strict):
    """MCP `display_to_user` publishes a durable human-facing message."""

    caller: CallerAgent
    binding_id: str | None = None
    cascade_id: str | None = None
    receipt: AdmissionReceipt | None = None
    content: Annotated[str, Field(min_length=1, pattern=r"\S")]
    suggestions: list[str] | None = None
    inbox_id: int | None = None
    operation_key: str | None = None


class DisplayToUserResult(_Strict):
    agent_uuid: str
    display_id: int
    content: str
    suggestions: list[str]
    created_at: str
    id: int | None = Field(default=None, exclude_if=_missing)
    agent_alias: LegacyAgentAlias | None = Field(default=None, exclude_if=_missing)
    inbox_id: int | None = Field(default=None, exclude_if=_missing)
    operation_key: str | None = Field(default=None, exclude_if=_missing)
    read_at: str | None = Field(default=None, exclude_if=_missing)
    publication_id: int | None = Field(default=None, exclude_if=_missing)


type AskQuestionType = Literal["text", "single_select", "multi_select"]


class AskOption(_Strict):
    id: NonBlank
    label: NonBlank
    description: NonBlank | None = None


class AskItem(_Strict):
    title: Annotated[NonBlank, Field(max_length=1000)]
    content: Annotated[str, Field(max_length=100_000)] | None = None
    type: AskQuestionType = "text"
    options: Annotated[list[AskOption], Field(min_length=1, max_length=20)] | None = None
    note_suggestion: Annotated[NonBlank, Field(max_length=2000)] | None = None

    @model_validator(mode="after")
    def _coherent_question(self) -> Self:
        if self.type == "text":
            if self.options is not None:
                raise ValueError("a text question cannot specify options")
            return self
        if self.options is None:
            raise ValueError("a choice question requires options")
        if len({option.id for option in self.options}) != len(self.options):
            raise ValueError("option ids must be unique")
        return self

    def to_question(self) -> AskQuestion:
        if self.type == "text":
            spec: ChoiceQuestion | TextQuestion = TextQuestion(
                type=QuestionType.TEXT, note_suggestion=self.note_suggestion
            )
        else:
            options = tuple(self.options or ())
            choice_type = (
                QuestionType.SINGLE_SELECT
                if self.type == "single_select"
                else QuestionType.MULTI_SELECT
            )
            spec = ChoiceQuestion(
                type=choice_type,
                options=[
                    QuestionOption(id=option.id, label=option.label, description=option.description)
                    for option in options
                ],
                note_suggestion=self.note_suggestion,
            )
        return AskQuestion(title=self.title, content=self.content, question=spec)


class AskQuery(_Strict):
    """MCP `ask` posts persistent structured questions to the human user."""

    caller: CallerAgent
    binding_id: str | None = None
    questions: Annotated[list[AskItem], Field(min_length=1)]
    operation_key: str | None = None

    def batch(self) -> AskBatch:
        return AskBatch(questions=[item.to_question() for item in self.questions])


class AskQuestionsResult(_Strict):
    agent_alias: LegacyAgentAlias | None
    agent_uuid: str
    question_ids: list[int]
    operation_key: str | None


class CloseQuestionQuery(_Strict):
    """MCP `close_question` withdraws one open question of the calling agent."""

    caller: CallerAgent
    binding_id: str | None = None
    question_id: int


class CloseQuestionResult(_Strict):
    agent_alias: LegacyAgentAlias | None
    agent_uuid: str
    question_id: int
    closed: Literal[True]


class ListOpenQuestionsQuery(_Strict):
    """MCP `list_open_questions` reads the calling agent's open questions."""

    caller: CallerAgent
    binding_id: str | None = None


class OpenQuestionRow(_Strict):
    id: int
    created_at: str
    title: str
    content: str | None
    question: QuestionSpec


class OpenQuestionsResult(_Strict):
    agent_uuid: str
    questions: list[OpenQuestionRow]


class SetStepsQuery(_Strict):
    """MCP `set_steps` replaces or clears the calling agent's visible steps checklist."""

    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        hide_input_in_errors=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {
                        "properties": {"steps": {"minItems": 1}},
                        "required": ["steps"],
                    },
                    "then": {"required": ["goal"]},
                    "else": {"not": {"required": ["goal"]}},
                }
            ]
        },
    )

    caller: CallerAgent
    binding_id: str | None = None
    goal: StepGoal | None = None
    steps: list[StepItemIn] = Field(max_length=MAX_AGENT_STEPS)

    @model_validator(mode="before")
    @classmethod
    def _clearing_goal(cls, data: object) -> object:
        return reject_goal_when_clearing(data)

    @model_validator(mode="after")
    def _goal_matches_steps(self) -> Self:
        validate_steps_goal(self.goal, has_steps=bool(self.steps))
        return self


class StepResultItem(_Strict):
    title: str
    status: StepStatus
    status_changed_at: str


class StepsResult(_Strict):
    agent_alias: LegacyAgentAlias | None
    agent_uuid: str
    goal: StepGoal | None
    steps: list[StepResultItem]
    updated_at: str | None
    max_visible_items: int

    @model_validator(mode="after")
    def _goal_matches_steps(self) -> Self:
        validate_steps_goal(self.goal, has_steps=bool(self.steps))
        return self
