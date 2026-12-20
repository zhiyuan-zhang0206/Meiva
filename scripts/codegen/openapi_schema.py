from typing import TypeAliasType

from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from pydantic.json_schema import JsonSchemaMode

from base.agents.history.context_breakdown import (
    ContextBreakdownResponse,
    ContextCategory,
    ContextSection,
)
from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.observation.snapshot import OpenQuestion
from base.agents.questions.model import OpenQuestionsFeed, PendingQuestion, QuestionsChanged
from base.agents.to_user.host_workspace import WorkspaceFileChunk
from base.agents.to_user.models import (
    ToUserDocument,
    WorkspaceDirListing,
    WorkspaceDocumentResponse,
    WorkspaceFileResponse,
)
from base.agents.upload_delivery.browser_submission import InboxSubmission
from base.agents.upload_delivery.host_attachments import (
    AttachmentDiscarded,
    AttachmentStaged,
    AttachmentWindow,
)
from base.agents.upload_delivery.models import Acceptance, DeliveryStatus, Object, StagedFile
from base.api_contracts.agent_contract import AgentStatus, Harness
from base.api_contracts.ask import AnswerQuestions, QuestionResult
from base.api_contracts.harness.values import AttachmentInfo, QuestionAnswer
from base.api_contracts.live_chat import (
    ActiveSchedule,
    AgentRoster,
    ChatViewState,
    ChatViewWrite,
    LiveChatEvent,
    LiveHostModel,
    LiveOperations,
    LiveRosterAgent,
    LiveShell,
    LiveSubagent,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.notification import Notification, NotificationSnapshot
from base.api_contracts.runtime_event import (
    ImageDimensions,
    Quote,
    RuntimeEventV2,
    SdkCall,
    TimelineUploadFile,
)
from base.api_contracts.status import (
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
from base.api_contracts.user_delivery import AgentStepsSnapshot
from base.api_contracts.web.attention import AttentionFocusIn
from base.api_contracts.web.commands import CommandItem, CommandsResponse
from base.api_contracts.web.config import (
    ConfigFieldWriteResult,
    ConfigWriteResult,
    ResolvedConfigView,
    ResolvedFieldView,
)
from base.api_contracts.web.feedback import SuggestionFeedback
from base.api_contracts.web.inventory import (
    SkillsView,
    SkillView,
)
from base.api_contracts.web.memory import MemoryNoteResponse
from base.api_contracts.web.receipts import (
    AttachedSendReceipt,
    CancelTurnReceipt,
    ChatViewReceipt,
    CompactQueuedReceipt,
    QuestionAnswerReceipt,
    Receipt,
    SendReceipt,
)
from base.api_contracts.web.schedules import (
    HostScheduleEntry,
    HostScheduleScopeIssue,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    ScheduleDeleteReply,
    ScheduleLogsView,
    ScheduleRunView,
)
from base.api_contracts.web.session import AuthAck, AuthCheck, BrowserError
from base.api_contracts.web.shell import ShellCaptureResponse
from base.api_contracts.web.statistics import AgentCost, AgentInspectStatistics, StatsTokens
from base.api_contracts.web.submissions import LabelSubmission, QuestionSubmission
from base.api_contracts.web.suggestions import ReplySuggestionResponse
from base.api_contracts.web.timeline import TimelinePage
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from base.host.resource.reading import ResourceSample
from ops.cluster_status import ClusterStatus

_RESPONSE_MODELS: tuple[type[object] | TypeAliasType, ...] = (
    Acceptance,
    ActiveSchedule,
    AgentCost,
    AgentInspectStatistics,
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
    DeliveryStatus,
    Harness,
    HostScheduleEntry,
    HostSchedulesSnapshot,
    HostScheduleScopeIssue,
    HostTurnActivity,
    ImageDimensions,
    LiveChatEvent,
    LiveHostModel,
    LiveHostPeerObservation,
    LiveHostStatus,
    LiveHostUsage,
    LiveOperations,
    LiveRosterAgent,
    LiveShell,
    LiveSubagent,
    LiveTimelinePage,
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
