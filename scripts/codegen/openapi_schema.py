from typing import TypeAliasType

from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from pydantic.json_schema import JsonSchemaMode

from base.agents.to_user.models import (
    ToUserDocument,
    WorkspaceDirListing,
    WorkspaceDocumentResponse,
    WorkspaceFileResponse,
)
from base.api_contracts.agent_contract import AgentStatus, Harness
from base.api_contracts.agent_liveness import AgentLivenessState
from base.api_contracts.conversation.ask import AnswerQuestions, QuestionResult
from base.api_contracts.conversation.context_breakdown import (
    ContextBreakdownResponse,
    ContextCategory,
    ContextSection,
)
from base.api_contracts.conversation.live_chat import (
    ActiveSchedule,
    AgentRoster,
    ChatViewState,
    ChatViewWrite,
    LiveHostModel,
    LiveOperations,
    LiveRosterAgent,
    LiveShell,
    LiveSubagent,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.conversation.open_question import (
    OpenQuestionsFeed,
    PendingQuestion,
    QuestionsChanged,
)
from base.api_contracts.conversation.timeline_note_registry import HarnessNoteDescriptor
from base.api_contracts.conversation.timeline_v4 import (
    ItemDeltaFrame,
    ItemUpsertFrame,
    ResyncFrame,
    TimelineItemMeta,
    TimelineItemV4,
    TimelinePageV4,
    TimelineStreamFrame,
)
from base.api_contracts.conversation.user_delivery import AgentStepsSnapshot
from base.api_contracts.harness.values import AttachmentInfo, QuestionAnswer
from base.api_contracts.host.create_agent import (
    CreateAgentHarnessOption,
    CreateAgentMachineRow,
    CreateAgentModelOption,
    CreateAgentOptionsSnapshot,
    CreateAgentResult,
    CreateAgentSubmission,
)
from base.api_contracts.host.status import (
    AgentMachineRow,
    HostTurnActivity,
    LiveHostPeerObservation,
    LiveHostStatus,
    LiveHostUsage,
    LiveSubscriptionBalances,
    MachineStatus,
    NodeStatusObservation,
    NodeStatusService,
    NodeStatusSnapshot,
    SubscriptionBalance,
    SubscriptionWindow,
)
from base.api_contracts.runtime_event import (
    ImageDimensions,
    Quote,
    RuntimeEventV2,
    SdkCall,
    TimelineUploadFile,
)
from base.api_contracts.web.statistics import AgentCost, AgentInspectStatistics, StatsTokens
from base.api_contracts.web.submissions import (
    LabelSubmission,
    QuestionSubmission,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from base.host.resource.reading import ResourceSample
from meiva_harness.agent.observation.snapshot import OpenQuestion
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    LabelResult,
)
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.browser_http.contracts.commands import CommandItem, CommandsResponse
from meiva_meta_harness.browser_http.contracts.config import (
    ConfigFieldWriteResult,
    ConfigWriteResult,
    ResolvedConfigView,
    ResolvedFieldView,
)
from meiva_meta_harness.browser_http.contracts.feedback import SuggestionFeedback
from meiva_meta_harness.browser_http.contracts.inventory import SkillsView, SkillView
from meiva_meta_harness.browser_http.contracts.memory import MemoryNoteResponse
from meiva_meta_harness.browser_http.contracts.receipts import (
    AttachedSendReceipt,
    CancelTurnReceipt,
    ChatViewReceipt,
    CompactQueuedReceipt,
    QuestionAnswerReceipt,
    Receipt,
    SendReceipt,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleEntry,
    HostScheduleScopeIssue,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    ScheduleDeleteReply,
    ScheduleLogsView,
    ScheduleRunView,
)
from meiva_meta_harness.browser_http.contracts.session import AuthAck, AuthCheck, BrowserError
from meiva_meta_harness.browser_http.contracts.shell import ShellCaptureResponse
from meiva_meta_harness.browser_http.contracts.suggestions import ReplySuggestionResponse
from meiva_meta_harness.browser_http.contracts.timeline import TimelinePage
from meiva_meta_harness.browser_http.notification_wire import Notification, NotificationSnapshot
from meiva_meta_harness.domain.to_user.host_workspace import WorkspaceFileChunk
from meiva_meta_harness.domain.upload_delivery.browser_submission import InboxSubmission
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentDiscarded,
    AttachmentStaged,
    AttachmentWindow,
)
from meiva_meta_harness.domain.upload_delivery.models import (
    Acceptance,
    DeliveryStatus,
    Object,
    StagedFile,
)
from meiva_meta_harness.operations.ops.cluster_status import ClusterStatus

_RESPONSE_MODELS: tuple[type[object] | TypeAliasType, ...] = (
    Acceptance,
    ActiveSchedule,
    AgentCost,
    AgentInspectStatistics,
    AgentLivenessState,
    AgentMachineRow,
    AgentRoster,
    AgentStatus,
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
    ClusterStatus,
    CommandItem,
    CommandsResponse,
    ConfigFieldWriteResult,
    ConfigWriteResult,
    ContextBreakdownResponse,
    ContextCategory,
    ContextSection,
    CreateAgentHarnessOption,
    CreateAgentMachineRow,
    CreateAgentModelOption,
    CreateAgentOptionsSnapshot,
    CreateAgentResult,
    DeliveryStatus,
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
    LiveHostPeerObservation,
    LiveHostStatus,
    LiveHostUsage,
    LiveOperations,
    LiveRosterAgent,
    LiveShell,
    LiveSubagent,
    LiveUserAgent,
    LiveSubscriptionBalances,
    MachineStatus,
    MemoryNoteResponse,
    NodeStatusObservation,
    NodeStatusService,
    NodeStatusSnapshot,
    Notification,
    NotificationSnapshot,
    Object,
    OpenQuestion,
    OpenQuestionsFeed,
    PendingQuestion,
    QuestionAnswerReceipt,
    QuestionResult,
    QuestionsChanged,
    Receipt,
    ReplySuggestionResponse,
    ResolvedConfigView,
    ResolvedFieldView,
    ResourceSample,
    RuntimeEventV2,
    ScheduleDeleteReply,
    ScheduleLogsView,
    ScheduleRunView,
    SdkCall,
    SendReceipt,
    ShellCaptureResponse,
    SkillView,
    SkillsView,
    StagedFile,
    StatsTokens,
    SubscriptionBalance,
    SubscriptionWindow,
    SuggestionFeedback,
    TimelinePage,
    TimelineUploadFile,
    ToUserDocument,
    WorkerObservation,
    WorkspaceDirListing,
    WorkspaceDocumentResponse,
    WorkspaceFileChunk,
    WorkspaceFileResponse,
)
_REQUEST_MODELS: tuple[type[object] | TypeAliasType, ...] = (
    AttentionFocusIn,
    ChatViewWrite,
    CreateAgentSubmission,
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
