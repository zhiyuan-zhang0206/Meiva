from typing import TypeAliasType

from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from pydantic.json_schema import JsonSchemaMode

from base.agents.to_user.models import (
    WorkspaceDirListing,
    WorkspaceDocumentResponse,
    WorkspaceFileResponse,
)
from base.api_contracts.conversation.chat.live_chat import (
    ActiveSchedule,
    AgentRoster,
    ChatViewState,
    ChatViewWrite,
    LiveDescendant,
    LiveHostModel,
    LiveOperations,
    LiveRosterAgent,
    LiveShell,
)
from base.api_contracts.conversation.chat.user_delivery import AgentStepsSnapshot
from base.api_contracts.conversation.questions.ask import AnswerQuestions, QuestionResult
from base.api_contracts.conversation.questions.open_question import (
    OpenQuestionsFeed,
    PendingQuestion,
    QuestionsChanged,
)
from base.api_contracts.conversation.timeline.timeline_note_registry import HarnessNoteDescriptor
from base.api_contracts.conversation.timeline.timeline_v4 import (
    ItemDeltaFrame,
    ItemUpsertFrame,
    ResyncFrame,
    TimelineItemMeta,
    TimelineItemV4,
    TimelinePageV4,
    TimelineStreamFrame,
)
from base.api_contracts.harness.values import AttachmentInfo, QuestionAnswer
from base.api_contracts.host.agents.create_agent import (
    CreateAgentHarnessOption,
    CreateAgentMachineRow,
    CreateAgentModelOption,
    CreateAgentOptionsSnapshot,
    CreateAgentResult,
    CreateAgentSubmission,
)
from base.api_contracts.host.transport.status import (
    HostTurnActivity,
    LiveHostUsage,
    LiveSubscriptionBalances,
    SubscriptionBalance,
    SubscriptionWindow,
)
from base.api_contracts.host.transport.web.statistics import (
    AgentCost,
    AgentInspectStatistics,
    StatsTokens,
)
from base.api_contracts.host.transport.web.submissions import (
    ForkSubmission,
    LabelSubmission,
    QuestionSubmission,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.agent_liveness import AgentLivenessState
from base.api_contracts.runtime.events import (
    ImageDimensions,
    Quote,
    SdkCall,
    TimelineUploadFile,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from mmhr.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    ForkResult,
    LabelResult,
)
from mmhr.browser_http.contracts.attention import AttentionFocusIn
from mmhr.browser_http.contracts.commands import CommandItem, CommandsResponse
from mmhr.browser_http.contracts.receipts import (
    AttachedSendReceipt,
    CancelTurnReceipt,
    ChatViewReceipt,
    CompactQueuedReceipt,
    QuestionAnswerReceipt,
    SendReceipt,
)
from mmhr.browser_http.contracts.schedules import (
    HostScheduleEntry,
    HostScheduleScopeIssue,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    ScheduleDeleteReply,
    ScheduleLogsView,
    ScheduleRunView,
)
from mmhr.browser_http.contracts.session import AuthAck, AuthCheck, BrowserError
from mmhr.browser_http.notification_wire import Notification, NotificationSnapshot
from mmhr.domain.upload_delivery.browser_submission import InboxSubmission
from mmhr.domain.upload_delivery.host_attachments import (
    AttachmentDiscarded,
    AttachmentStaged,
    AttachmentWindow,
)

_RESPONSE_MODELS: tuple[type[object] | TypeAliasType, ...] = (
    ActiveSchedule,
    AgentCost,
    AgentInspectStatistics,
    AgentLivenessState,
    AgentRoster,
    AgentStepsSnapshot,
    AnswerQuestions,
    AttachmentDiscarded,
    AttachmentInfo,
    AttachmentStaged,
    AttachmentWindow,
    AttachedSendReceipt,
    AuthAck,
    AuthCheck,
    BrowserError,
    CancelTurnReceipt,
    CompactQueuedReceipt,
    ChatViewReceipt,
    ChatViewState,
    CommandItem,
    CommandsResponse,
    CreateAgentHarnessOption,
    CreateAgentMachineRow,
    CreateAgentModelOption,
    CreateAgentOptionsSnapshot,
    CreateAgentResult,
    ForkResult,
    Harness,
    HostScheduleEntry,
    HostSchedulesSnapshot,
    HostScheduleScopeIssue,
    HostTurnActivity,
    ImageDimensions,
    HarnessNoteDescriptor,
    ItemDeltaFrame,
    ItemUpsertFrame,
    LabelResult,
    ResyncFrame,
    TimelineItemMeta,
    TimelineItemV4,
    TimelinePageV4,
    TimelineStreamFrame,
    LiveHostModel,
    LiveHostUsage,
    LiveOperations,
    LiveRosterAgent,
    LiveShell,
    LiveDescendant,
    LiveSubscriptionBalances,
    Notification,
    NotificationSnapshot,
    OpenQuestionsFeed,
    PendingQuestion,
    QuestionAnswerReceipt,
    QuestionResult,
    QuestionsChanged,
    ScheduleDeleteReply,
    ScheduleLogsView,
    ScheduleRunView,
    SdkCall,
    SendReceipt,
    StatsTokens,
    SubscriptionBalance,
    SubscriptionWindow,
    TimelineUploadFile,
    WorkspaceDirListing,
    WorkspaceDocumentResponse,
    WorkspaceFileResponse,
)
_REQUEST_MODELS: tuple[type[object] | TypeAliasType, ...] = (
    AttentionFocusIn,
    ChatViewWrite,
    CreateAgentSubmission,
    ForkSubmission,
    HostScheduleTarget,
    InboxSubmission,
    LabelSubmission,
    QuestionSubmission,
    QuestionAnswer,
    Quote,
)


def openapi_schema(version: str) -> dict[str, object]:
    model_groups: tuple[tuple[JsonSchemaMode, tuple[type[object] | TypeAliasType, ...]], ...] = (
        ("serialization", _RESPONSE_MODELS),
        ("validation", _REQUEST_MODELS),
    )
    adapters: list[tuple[str, JsonSchemaMode, TypeAdapter[object]]] = [
        (model.__name__, mode, TypeAdapter(model))
        for mode, models in model_groups
        for model in models
    ]
    _, definitions = TypeAdapter.json_schemas(adapters, ref_template="#/components/schemas/{model}")
    schemas = object_of(jsonable_encoder, object_mapping(definitions)["$defs"], exclude_none=True)
    if not is_object_dict(schemas):
        raise TypeError("Pydantic did not generate OpenAPI schema components")
    return {
        "openapi": "3.1.0",
        "info": {"title": "Meiva frontend contracts", "version": version},
        "paths": {},
        "components": {"schemas": dict(sorted(schemas.items()))},
    }
