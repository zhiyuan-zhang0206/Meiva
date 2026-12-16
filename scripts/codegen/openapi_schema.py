from typing import TypeAliasType

from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from pydantic.json_schema import JsonSchemaMode

from base.agents.history.context_breakdown import (
    ContextBreakdownResponse,
    ContextCategory,
    ContextSection,
)
from base.agents.messages.quote import QuoteV2
from base.agents.observation.roster import (
    AgentCard,
    AgentDirectoryPage,
    AgentLineage,
    AgentRoster,
    MeivaWorker,
)
from base.agents.observation.snapshot import OpenQuestion
from base.agents.to_user.models import (
    OngoingDocument,
    ToUserDocument,
    WorkspaceDirListing,
    WorkspaceFileResponse,
)
from base.agents.upload_delivery.models import Acceptance, DeliveryStatus, Object, StagedFile
from base.api_contracts.agent_contract import AgentStatus, Harness, HarnessCapabilities
from base.api_contracts.ask import AnswerQuestions, QuestionResult
from base.api_contracts.config import (
    ConfigFieldWriteResult,
    ConfigWriteResult,
    ResolvedConfigView,
    ResolvedFieldView,
)
from base.api_contracts.launch_retry import RetryLaunchAccepted
from base.api_contracts.live_chat import (
    ActiveSchedule,
    ChatViewState,
    ChatViewWrite,
    LiveHostModel,
    LiveOperations,
    LiveOperatorAgent,
    LiveShell,
    LiveSubagent,
    WorkerObservation,
)
from base.api_contracts.question import QuestionAnswer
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
from base.api_contracts.user_delivery import (
    AdvancePublicationSeen,
    ClearPublicationUnread,
    MarkPublicationUnread,
    MarkSeen,
    PublicationReadQueued,
    PublicationReadResult,
    SeenResult,
    UserMessage,
)
from base.api_contracts.web.alerts import FiringAlerts
from base.api_contracts.web.attention import AttentionFocusIn
from base.api_contracts.web.commands import CommandItem
from base.api_contracts.web.feedback import SuggestionFeedback
from base.api_contracts.web.inventory import (
    InventoryAggregate,
    InventoryItemAggregate,
    InventoryItemHostState,
    InventoryItemWriteResult,
    InventoryWriteResult,
    SkillsView,
    SkillView,
    UiContributionsResponse,
    UiStatContribution,
)
from base.api_contracts.web.memory import MemoryNoteResponse
from base.api_contracts.web.publications import UserMessageFeed
from base.api_contracts.web.schedules import (
    HostScheduleEntry,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    ScheduleCreate,
    ScheduleLogsView,
    ScheduleRunView,
    ScheduleSummary,
    ScheduleUpdate,
    ScheduleView,
)
from base.api_contracts.web.shell import ShellCaptureResponse
from base.api_contracts.web.statistics import AgentCost, StatsTokens
from base.api_contracts.web.suggestions import ReplySuggestionResponse
from base.api_contracts.web.timeline import TimelinePage
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from base.host.resource.reading import ResourceSample
from ops.cluster_status import ClusterStatus
from ops.rpc_schemas import (
    CompactAgentResponse,
    InterruptAgentResponse,
    RestartAgentResponse,
    SpawnAgentRequest,
    SpawnedAgent,
)
from scripts.codegen.web_schemas.agents import (
    AgentMessageEnqueued,
    AgentRow,
    AgentVisibilityResult,
    AttentionCounts,
    PendingInbound,
    QuestionItem,
    QuestionsFeed,
    TokenUsageResponse,
)
from scripts.codegen.web_schemas.cluster import (
    ClusterPanel,
    PluginStat,
    ServiceItem,
    ServicesStatus,
    StatsAttention,
    StatsDashboard,
    SystemStatus,
)
from scripts.codegen.web_schemas.inspector import (
    AgentInspectLive,
    AgentInspectStatistics,
    BackgroundTask,
    BackgroundTaskUnavailable,
    InspectorScheduleInfo,
    ShellTaskDetail,
)
from scripts.codegen.web_schemas.models import (
    HarnessAvailability,
    HarnessModelOption,
    ModelsResponse,
)
from scripts.codegen.web_schemas.plugins import ClusterPluginSaved, ClusterPluginsView
from scripts.codegen.web_schemas.uploads import UploadSendRequest

_RESPONSE_MODELS: tuple[type[object], ...] = (
    Acceptance,
    ActiveSchedule,
    AgentCard,
    AgentCost,
    AgentDirectoryPage,
    AgentInspectLive,
    AgentInspectStatistics,
    AgentLineage,
    AgentMachineRow,
    AgentMessageEnqueued,
    AgentRoster,
    AgentRow,
    AgentStatus,
    AgentVisibilityResult,
    AnswerQuestions,
    AttentionCounts,
    BackgroundTask,
    BackgroundTaskUnavailable,
    ChatViewState,
    ClusterPanel,
    ClusterPluginSaved,
    ClusterPluginsView,
    ClusterStatus,
    CommandItem,
    CompactAgentResponse,
    ConfigFieldWriteResult,
    ConfigWriteResult,
    ContextBreakdownResponse,
    ContextCategory,
    ContextSection,
    DeliveryStatus,
    FiringAlerts,
    Harness,
    HarnessAvailability,
    HarnessCapabilities,
    HarnessModelOption,
    HostScheduleEntry,
    HostSchedulesSnapshot,
    HostTurnActivity,
    ImageDimensions,
    InspectorScheduleInfo,
    InterruptAgentResponse,
    InventoryAggregate,
    InventoryItemAggregate,
    InventoryItemHostState,
    InventoryItemWriteResult,
    InventoryWriteResult,
    LiveHostModel,
    LiveHostPeerObservation,
    LiveHostStatus,
    LiveHostUsage,
    LiveOperations,
    LiveOperatorAgent,
    LiveShell,
    LiveSubagent,
    LiveSubscriptionBalances,
    MachineStatus,
    MeivaWorker,
    MemoryNoteResponse,
    ModelsResponse,
    NodeStatusObservation,
    NodeStatusService,
    NodeStatusSnapshot,
    Object,
    OngoingDocument,
    OpenQuestion,
    PendingInbound,
    PluginStat,
    PublicationReadQueued,
    PublicationReadResult,
    QuestionItem,
    QuestionResult,
    QuestionsFeed,
    ReplySuggestionResponse,
    ResolvedConfigView,
    ResolvedFieldView,
    ResourceSample,
    RestartAgentResponse,
    RetryLaunchAccepted,
    RuntimeEventV2,
    ScheduleCreate,
    ScheduleLogsView,
    ScheduleRunView,
    ScheduleSummary,
    ScheduleView,
    SdkCall,
    SeenResult,
    ServiceItem,
    ServicesStatus,
    ShellCaptureResponse,
    ShellTaskDetail,
    SkillView,
    SkillsView,
    SpawnedAgent,
    StagedFile,
    StatsAttention,
    StatsDashboard,
    StatsTokens,
    SubscriptionBalance,
    SubscriptionWindow,
    SuggestionFeedback,
    SystemStatus,
    TimelinePage,
    TimelineUploadFile,
    ToUserDocument,
    TokenUsageResponse,
    UiContributionsResponse,
    UiStatContribution,
    UserMessage,
    UserMessageFeed,
    WorkerObservation,
    WorkspaceDirListing,
    WorkspaceFileResponse,
)
_REQUEST_MODELS: tuple[type[object] | TypeAliasType, ...] = (
    SpawnAgentRequest,
    AdvancePublicationSeen,
    AttentionFocusIn,
    ChatViewWrite,
    ClearPublicationUnread,
    HostScheduleTarget,
    MarkPublicationUnread,
    MarkSeen,
    QuestionAnswer,
    Quote,
    QuoteV2,
    ScheduleUpdate,
    UploadSendRequest,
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
