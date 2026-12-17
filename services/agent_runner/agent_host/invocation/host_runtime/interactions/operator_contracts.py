import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from base.agents.inbox.host_write import DeliveryReceipt
from base.agents.messages.quote import HostChatQuote
from base.agents.to_user.models import WorkspaceDocumentKind
from base.api_contracts.ask import AnswerQuestions
from base.api_contracts.live_chat import LiveWatch
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq, Seq
from base.api_contracts.web.statistics import StatsWindowHours
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

from ..config import InboxID, StrictJSON


class OperatorSubmit(StrictJSON):
    agent: UUID
    operation_key: str
    content: str
    quote: HostChatQuote | None = None


class OperatorAgentTarget(StrictJSON):
    agent: UUID


class OperatorActivityQuery(OperatorAgentTarget):
    hours: StatsWindowHours | None = None


class OperatorAnswerQuestions(OperatorAgentTarget):
    operation_key: str
    answers: AnswerQuestions


class OperatorReadTurn(StrictJSON):
    agent: UUID
    inbox_id: InboxID


class OperatorResolveAlias(StrictJSON):
    alias: LegacyAgentAlias


class OperatorCancelTurn(StrictJSON):
    agent: UUID
    inbox_id: ConfirmedSeq
    generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]


class OperatorReconcileTurn(OperatorReadTurn):
    generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]
    session_id: (
        Annotated[str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")] | None
    ) = None
    provider_turn_id: Annotated[str, Field(max_length=256, pattern=r"\S")] | None = None
    dry_run: bool


class OperatorSettleTurn(OperatorReadTurn):
    generation: Annotated[int, Field(ge=0, le=MAX_SEQ)]
    dry_run: bool


class OperatorTimelineTail(StrictJSON):
    agent: UUID
    after_id: Annotated[int, Field(ge=0, le=MAX_SEQ)] = 0
    limit: Annotated[int, Field(ge=1, le=64)] = 32


class OperatorTimelinePage(OperatorTimelineTail):
    before_id: Annotated[int, Field(gt=0, le=MAX_SEQ)] | None = None
    order: Literal["asc", "desc"] = "asc"
    scope_generation: Annotated[int, Field(ge=0, le=MAX_SEQ)] | None = None
    before_prior_id: Annotated[str, Field(max_length=256)] | None = None


class OperatorWorkspaceDocument(OperatorAgentTarget):
    kind: WorkspaceDocumentKind


class OperatorScopedWatch(OperatorAgentTarget):
    watch: LiveWatch


class OperatorHistory(StrictJSON):
    agent: UUID
    after_id: Seq = "0"
    limit: Annotated[int, Field(ge=1, le=64)] = 32


class AgentSend(StrictJSON):
    agent: UUID
    operation_key: str
    content: str
    source: UUID


type RoutedOperatorRequest = (
    OperatorSubmit | OperatorCancelTurn | OperatorTimelinePage | OperatorActivityQuery
)
type JSONAnswer = tuple[int, bytes, str]


def operator_json(status: int, response: dict[str, object]) -> JSONAnswer:
    return status, json.dumps(response).encode(), "application/json"


def operator_receipt(receipt: DeliveryReceipt) -> dict[str, object]:
    return {
        "agent": str(receipt.agent),
        "generation": receipt.generation,
        "operation_key": receipt.operation_key.value,
        "digest": receipt.digest,
        "inbox_id": receipt.inbox_id,
        "inbox_operation_id": receipt.inbox_operation_id,
    }
