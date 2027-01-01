# meiva:note
# User HTTP wire contracts shared by the Browser HTTP gateway, the host-local
# user routes, the capability user bindings and the peer user relay.
# The capability operation table references these strict models as each user
# binding's request contract; the HTTP edge only parses paths, query strings and
# session authentication.
# meiva:link mmhr/agent_host/invocation/host_runtime/capabilities/README.md

import json
from datetime import datetime
from operator import not_
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import UUID7, Field, RootModel, model_validator

from base.agents.to_user.models import WorkspaceDocumentKind
from base.api_contracts.conversation.chat.live_chat import LiveTurnID
from base.api_contracts.conversation.inbox.inbox_delivery import StrictInboxDelivery
from base.api_contracts.conversation.inbox.quote import HostChatQuote
from base.api_contracts.conversation.questions.ask import AnswerQuestions
from base.api_contracts.conversation.timeline.timeline_v4 import (
    DEFAULT_TIMELINE_PAGE_LIMIT,
    MAX_TIMELINE_PAGE_LIMIT,
)
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import RestartLetter
from base.api_contracts.host.transport.web.statistics import StatsWindowHours
from base.api_contracts.host.transport.web.submissions import LabelText
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.events import ConfirmedSeq, Seq
from mmhr.agent_host.invocation.host_runtime.user_views.user_attachments import (
    AttachmentSend,
)
from mmhr.browser_http.contracts.receipts import (
    AppliedAt,
    Receipt,
    SendReceipt,
    not_applied,
)
from mmhr.domain.inbox.host_write import DeliveryReceipt
from mmhr.domain.upload_delivery.host_attachments import (
    AttachmentPart,
    AttachmentRequest,
)

from ...config import InboxID, StrictJSON

RUNTIME_CONFIGURE_PATH = "/host-local/agents/runtime"


class UserEmpty(StrictJSON):
    pass


class UserSubmit(StrictJSON):
    agent: UUID
    operation_key: str
    content: str
    quote: HostChatQuote | None = None
    delivery: StrictInboxDelivery | None = None


class UserAgentTarget(StrictJSON):
    agent: UUID


class UserNest(UserAgentTarget):
    nested_under: UUID7 | None
    """The Agent to put it under, on any host; None puts it back where it was born."""


class NestResult(UserAgentTarget):
    nested_under: UUID7 | None
    applied: AppliedAt | None = Field(default=None, exclude_if=not_applied)


class UserFork(UserAgentTarget):
    label: LabelText = ""
    prompt: Annotated[str, Field(min_length=1, max_length=16_384)] | None = None


class ForkResult(StrictJSON):
    agent: UUID7
    alias: str | None
    node: str
    harness: Harness
    model: str
    reasoning_effort: str | None = None
    label: str | None = None
    fork_source_agent: UUID7
    status: Literal["forked", "scheduled"]


class UserLabel(UserAgentTarget):
    label: LabelText


class LabelResult(UserAgentTarget):
    label: str | None
    applied: AppliedAt | None = Field(default=None, exclude_if=not_applied)


type _RuntimeModel = Annotated[str, Field(pattern=r"\S", max_length=256)]


class _RuntimeSettings[Model: str | None](StrictJSON):
    harness: Harness | None = None
    model: Model
    reasoning_effort: str | None = None


class RuntimePin(_RuntimeSettings[_RuntimeModel]):
    pass


class HarnessTransition(StrictJSON):
    from_harness: Harness
    to_harness: Harness
    reason: str
    decided_at: datetime
    inbox_id: InboxID | None = Field(default=None, exclude_if=not_)
    wake: bool | None = Field(default=None, exclude_if=not_)


def _missing(value: object) -> bool:
    return value is None


# meiva:note
# A change of what an Agent runs on that waits for the end of its turn. There is one per Agent: a
# later request replaces it, under a new `revision`; what was read, checked or written for one revision
# holds for that one alone. `target` None goes back to the birth configuration. `transition` and
# `message`, the letter to the successor, describe the runtime transition. `handing_over`: the Agent asked
# for the switch itself and ends its turn, so new messages are left to its successor.
class PendingRuntime(StrictJSON):
    revision: str
    target: RuntimePin | None
    transition: HarnessTransition | None = None
    message: RestartLetter | None = Field(default=None, exclude_if=_missing)
    handing_over: bool = Field(default=False, exclude_if=not_)


class StoredRuntimePin(_RuntimeSettings[_RuntimeModel | None]):
    transition: HarnessTransition | None = None


# `meiva agents configure`: a runtime pin for the Agent's later turns, or `None` to clear it. A turn
# that runs goes on as it is.
class UserConfigure(UserAgentTarget):
    override: RuntimePin | None
    message: RestartLetter | None = None


class UserActivityQuery(UserAgentTarget):
    hours: StatsWindowHours | None = None


class UserCommandsQuery(StrictJSON):
    agent: UUID | None = None


class UserAnswerQuestions(UserAgentTarget):
    operation_key: str
    answers: AnswerQuestions


class UserCancelTurn(StrictJSON):
    agent: UUID
    turn_id: LiveTurnID


class UserTimelinePage(StrictJSON):
    agent: UUID
    before_seq: ConfirmedSeq | None = None
    after_seq: Seq | None = None
    limit: Annotated[int, Field(ge=1, le=MAX_TIMELINE_PAGE_LIMIT)] = DEFAULT_TIMELINE_PAGE_LIMIT

    @model_validator(mode="after")
    def validate_cursors(self) -> Self:
        if self.before_seq is not None and self.after_seq is not None:
            raise ValueError("before_seq and after_seq are mutually exclusive")
        return self


class UserWorkspaceDocument(UserAgentTarget):
    kind: WorkspaceDocumentKind


class AgentSend(StrictJSON):
    agent: UUID
    operation_key: str
    content: str
    source: UUID


type AttachmentSubmission = AttachmentSend | AttachmentPart | AttachmentRequest


class UserAttachmentRequest(RootModel[AttachmentSubmission]):
    """One attachment request: a staged part, a read/discard request or a chat send."""


type JSONAnswer = tuple[int, bytes, str]


def user_json(status: int, response: dict[str, object]) -> JSONAnswer:
    return status, json.dumps(response).encode(), "application/json"


def user_receipt(receipt: DeliveryReceipt) -> Receipt:
    return Receipt(
        agent=receipt.agent,
        operation_key=receipt.operation_key.value,
        digest=receipt.digest,
        inbox_id=receipt.inbox_id,
        inbox_operation_id=receipt.inbox_operation_id,
    )


def send_receipt(receipt: DeliveryReceipt, *, inserted: bool) -> SendReceipt:
    base = user_receipt(receipt)
    return SendReceipt(
        agent=base.agent,
        operation_key=base.operation_key,
        digest=base.digest,
        inbox_id=base.inbox_id,
        inbox_operation_id=base.inbox_operation_id,
        inserted=inserted,
    )
