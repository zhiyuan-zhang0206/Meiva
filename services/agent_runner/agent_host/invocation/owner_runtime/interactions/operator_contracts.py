from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from base.agents.messages.quote import OwnerChatQuote
from base.agents.to_user.models import WorkspaceDocumentKind
from base.api_contracts.ask import AnswerQuestions
from base.api_contracts.live_chat import LiveWatch
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq, Seq
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAlias

from ..config import InboxID, StrictJSON


class OperatorSubmit(StrictJSON):
    agent: UUID
    operation_key: str
    content: str
    quote: OwnerChatQuote | None = None


class OperatorAgentTarget(StrictJSON):
    agent: UUID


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
