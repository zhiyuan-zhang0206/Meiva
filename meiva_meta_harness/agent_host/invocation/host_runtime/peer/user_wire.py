from typing import Annotated, Self
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    ActiveSchedule,
    LiveHostModel,
    LiveOperations,
    LiveShell,
    LiveSubagent,
    LiveUserAgent,
    WorkerObservation,
)
from base.api_contracts.conversation.live_chat import (
    LiveNodeID as NodeID,
)
from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.runtime_event import ConfirmedSeq
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction
from meiva_meta_harness.browser_http.notification_wire import Notification, NotificationSnapshot
from meiva_meta_harness.cluster.authority.peer_contract.trust import canonical_json

USER_PEER_PATH = "/host-local/user-peer"
USER_DIRECTORY_PATH = "/host-local/user-peer-directory"
USER_ROSTER_PATH = "/host-local/user-peer-roster"
USER_NOTIFICATIONS_PATH = "/host-local/user-peer-notifications"
MAX_USER_REQUEST = 64 << 10
MAX_USER_REPLY = 8 << 20

__all__ = [
    "MAX_USER_REPLY",
    "MAX_USER_REQUEST",
    "USER_DIRECTORY_PATH",
    "USER_NOTIFICATIONS_PATH",
    "USER_PEER_PATH",
    "USER_ROSTER_PATH",
    "ActiveSchedule",
    "Digest",
    "LiveHostModel",
    "LiveOperations",
    "LiveShell",
    "LiveSubagent",
    "LiveUserAgent",
    "NodeID",
    "PeerDirectoryReply",
    "PeerDirectoryRequest",
    "PeerNotificationsReply",
    "PeerNotificationsRequest",
    "PeerRosterReply",
    "PeerUserRequest",
    "ReplyStatus",
    "RosterFocus",
    "ScopedUserCall",
    "UserAction",
    "UserReply",
    "WorkerObservation",
    "live_operations",
]

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type ReplyStatus = Annotated[int, Field(ge=200, le=599)]
type HostID = NodeID


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class PeerUserRequest(_Wire):
    """One user call from the node that serves the frontend to the node that hosts the Agent."""

    ingress: HostID
    agent: UUID7
    action: UserAction
    values: dict[str, JsonValue]


class UserReply(_Wire):
    status: ReplyStatus
    values: dict[str, JsonValue]


class RosterFocus(_Wire):
    """The one Agent the user opened, by UUID or alias: listed even when it is a hidden worker."""

    agent: UUID7 | None = None
    alias: ConfirmedSeq | None = None

    @model_validator(mode="after")
    def one_identity(self) -> Self:
        if (self.agent is None) == (self.alias is None):
            raise ValueError("a roster focus names exactly one of agent or alias")
        return self

    def matches(self, agent: UUID, alias: str | int | None) -> bool:
        return agent == self.agent or (alias is not None and str(alias) == self.alias)


def _no_focus(value: RosterFocus | None) -> bool:
    return value is None


class _PeerRosterRequest(_Wire):
    ingress: HostID


class PeerDirectoryRequest(_PeerRosterRequest):
    focus: RosterFocus | None = Field(default=None, exclude_if=_no_focus)


class PeerDirectoryReply(_Wire):
    node: HostID
    agents: tuple[RosterAgent, ...]

    @model_validator(mode="after")
    def own_agents(self) -> Self:
        for row in self.agents:
            _ = Harness(row.harness)
        if any(row.node != self.node for row in self.agents):
            raise ValueError("Directory agent belongs to another Host")
        if len({row.agent for row in self.agents}) != len(self.agents):
            raise ValueError("Directory contains duplicate Agents")
        return self


class PeerRosterReply(_Wire):
    node: HostID
    agents: tuple[LiveUserAgent, ...]
    parents: dict[UUID7, UUID7]
    workers: tuple[WorkerObservation, ...]

    @model_validator(mode="after")
    def own_agents(self) -> Self:
        if any(
            row.node != self.node for row in (*self.agents, *(item.worker for item in self.workers))
        ):
            raise ValueError("Roster row belongs to another Host")
        if len({row.agent for row in self.agents}) != len(self.agents):
            raise ValueError("Roster contains duplicate Agents")
        return self


class PeerNotificationsRequest(_PeerRosterRequest):
    """One host's request for another known host's local notification snapshot."""


class PeerNotificationsReply(_Wire):
    node: HostID
    notifications: tuple[Notification, ...]

    @model_validator(mode="after")
    def ordered_notifications(self) -> Self:
        _ = NotificationSnapshot(notifications=self.notifications, unavailable_hosts=())
        return self


class ScopedUserCall(_Wire):
    action: UserAction
    agent: UUID7
    values: dict[str, JsonValue]


def live_operations() -> LiveOperations:
    """A cluster member may do everything a user can do; the cluster token is the gate."""
    return LiveOperations(
        submit=True,
        stop=True,
        set_chat_visibility=True,
        advance_chat_seen=True,
        mark_chat_unread=True,
        clear_chat_unread=True,
        workspace_files=True,
        attachments=True,
        activity=True,
    )
