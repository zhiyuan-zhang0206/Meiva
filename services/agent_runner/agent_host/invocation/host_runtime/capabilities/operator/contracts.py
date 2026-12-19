# meiva:note
# Operator HTTP wire contracts shared by the Browser HTTP gateway, the host-local
# operator routes, the capability operator bindings and the peer operator relay.
# The capability operation table references these strict models as each operator
# binding's request contract; the HTTP edge only parses paths, query strings and
# session authentication.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

import json
from datetime import datetime
from operator import not_
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, RootModel, model_validator

from base.agents.history.live_cursor import LiveCursor
from base.agents.inbox.host_write import DeliveryReceipt
from base.agents.incarnation.host_sdk import RestartLetter
from base.agents.messages.quote import HostChatQuote
from base.agents.to_user.models import WorkspaceDocumentKind
from base.agents.upload_delivery.host_attachments import (
    AttachmentPart,
    AttachmentRequest,
)
from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import AnswerQuestions
from base.api_contracts.inbox_delivery import StrictInboxDelivery
from base.api_contracts.live_chat import LiveWatch
from base.api_contracts.runtime_event import ConfirmedSeq, Seq
from base.api_contracts.web.statistics import StatsWindowHours
from base.lm.effort import EFFORT_VOCAB

from ...config import InboxID, StrictJSON
from ...peer.agent_label import LabelText
from ...peer.operator_attachments import AttachmentSend

RUNTIME_CONFIGURE_PATH = "/host-local/agents/runtime"


class OperatorEmpty(StrictJSON):
    pass


class OperatorSubmit(StrictJSON):
    agent: UUID
    operation_key: str
    content: str
    quote: HostChatQuote | None = None
    delivery: StrictInboxDelivery | None = None


class OperatorAgentTarget(StrictJSON):
    agent: UUID


class OperatorLabel(OperatorAgentTarget):
    label: LabelText


class LabelBody(StrictJSON):
    label: str


class LabelResult(OperatorAgentTarget):
    label: str | None


class QuotaFallbackEntry(StrictJSON):
    harness: Harness
    model: Annotated[str, Field(pattern=r"\S", max_length=256)]
    reasoning_effort: str | None = None

    @model_validator(mode="after")
    def validate_effort(self) -> Self:
        if self.reasoning_effort is not None and self.reasoning_effort not in EFFORT_VOCAB:
            raise ValueError("Unknown fallback reasoning effort")
        if self.reasoning_effort == "ultra" and self.harness is not Harness.CODEX:
            raise ValueError("Ultra reasoning effort requires Codex")
        return self


type _RuntimeModel = Annotated[str, Field(pattern=r"\S", max_length=256)]


class _RuntimeSettings[Model: str | None](StrictJSON):
    harness: Harness | None = None
    model: Model
    reasoning_effort: str | None = None
    quota_fallback: Annotated[tuple[QuotaFallbackEntry, ...], Field(max_length=4)] | None = None

    @model_validator(mode="after")
    def validate_fallback(self) -> Self:
        harnesses = tuple(entry.harness for entry in self.quota_fallback or ())
        if len(harnesses) != len(set(harnesses)):
            raise ValueError("A fallback list can name each harness once")
        if Harness.MEIVA in harnesses and harnesses[-1] is not Harness.MEIVA:
            raise ValueError("The API-billed Meiva harness must be last")
        return self


class RuntimePin(_RuntimeSettings[_RuntimeModel]):
    pass


class QuotaTransition(StrictJSON):
    from_harness: Harness
    to_harness: Harness
    reason: str
    decided_at: datetime
    inbox_id: InboxID | None = Field(default=None, exclude_if=not_)
    wake: bool | None = Field(default=None, exclude_if=not_)
    letter: str | None = Field(default=None, exclude=True)


class PendingHarnessRestart(StrictJSON):
    target: QuotaFallbackEntry
    transition: QuotaTransition


class StoredRuntimePin(_RuntimeSettings[_RuntimeModel | None]):
    quota_transition: QuotaTransition | None = None


# `meiva agents configure`: a runtime pin for the Agent's later turns, or `None` to clear it.
class OperatorConfigure(OperatorAgentTarget):
    override: RuntimePin | None
    message: RestartLetter | None = None


class OperatorActivityQuery(OperatorAgentTarget):
    hours: StatsWindowHours | None = None


class OperatorCommandsQuery(StrictJSON):
    agent: UUID | None = None


class OperatorLiveRosterQuery(StrictJSON):
    focus: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=36,
                pattern=r"^(?:[1-9][0-9]{0,18}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$",
            ),
        ]
        | None
    ) = None


class OperatorAnswerQuestions(OperatorAgentTarget):
    operation_key: str
    answers: AnswerQuestions


class QuestionAnswerReceipt(OperatorAgentTarget):
    operation_key: str
    inbox_id: InboxID


class OperatorReadTurn(OperatorAgentTarget):
    inbox_id: InboxID


class OperatorCancelTurn(StrictJSON):
    agent: UUID
    inbox_id: ConfirmedSeq


class OperatorReconcileTurn(OperatorReadTurn):
    session_id: (
        Annotated[str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")] | None
    ) = None
    provider_turn_id: Annotated[str, Field(max_length=256, pattern=r"\S")] | None = None
    dry_run: bool


class OperatorSettleTurn(OperatorReadTurn):
    dry_run: bool


class OperatorTimelineTail(StrictJSON):
    agent: UUID
    after: LiveCursor | None = None
    limit: Annotated[int, Field(ge=1, le=64)] = 32


class OperatorTimelinePage(OperatorTimelineTail):
    before: LiveCursor | None = None
    order: Literal["asc", "desc"] = "asc"
    before_prior_id: Annotated[str, Field(max_length=256)] | None = None


class OperatorWorkspaceDocument(OperatorAgentTarget):
    kind: WorkspaceDocumentKind


class OperatorScopedWatch(OperatorAgentTarget):
    watch: LiveWatch


class OperatorTimelineRequest(RootModel[OperatorTimelinePage | OperatorScopedWatch]):
    """One scoped timeline call: a page query or a live Chat watch."""


class OperatorHistory(StrictJSON):
    agent: UUID
    after_id: Seq = "0"
    limit: Annotated[int, Field(ge=1, le=64)] = 32


class AgentSend(StrictJSON):
    agent: UUID
    operation_key: str
    content: str
    source: UUID


type AttachmentSubmission = AttachmentSend | AttachmentPart | AttachmentRequest


class OperatorAttachmentRequest(RootModel[AttachmentSubmission]):
    """One attachment request: a staged part, a read/discard request or a chat send."""


type JSONAnswer = tuple[int, bytes, str]


def operator_json(status: int, response: dict[str, object]) -> JSONAnswer:
    return status, json.dumps(response).encode(), "application/json"


class Receipt(StrictJSON):
    agent: UUID
    operation_key: str
    digest: str
    inbox_id: InboxID
    inbox_operation_id: str


class SendReceipt(Receipt):
    inserted: bool


def operator_receipt(receipt: DeliveryReceipt) -> Receipt:
    return Receipt(
        agent=receipt.agent,
        operation_key=receipt.operation_key.value,
        digest=receipt.digest,
        inbox_id=receipt.inbox_id,
        inbox_operation_id=receipt.inbox_operation_id,
    )


def send_receipt(receipt: DeliveryReceipt, *, inserted: bool) -> SendReceipt:
    base = operator_receipt(receipt)
    return SendReceipt(
        agent=base.agent,
        operation_key=base.operation_key,
        digest=base.digest,
        inbox_id=base.inbox_id,
        inbox_operation_id=base.inbox_operation_id,
        inserted=inserted,
    )
