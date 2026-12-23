from typing import Annotated, Self
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, JsonValue, model_validator

from base.api_contracts.conversation.live_chat import (
    LiveNodeID as NodeID,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.contracts import RosterFocus
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction
from meiva_meta_harness.browser_http.notification_wire import Notification, NotificationSnapshot
from meiva_meta_harness.domain.peer_contract.trust import canonical_json

USER_PEER_PATH = "/host-local/user-peer"
USER_DIRECTORY_PATH = "/host-local/user-peer-directory"
USER_ROSTER_PATH = "/host-local/user-peer-roster"
USER_NOTIFICATIONS_PATH = "/host-local/user-peer-notifications"
USER_SUBTREE_PATH = "/host-local/user-peer-subtree"
USER_BIRTHS_PATH = "/host-local/user-peer-births"
MAX_USER_REQUEST = 64 << 10
MAX_USER_REPLY = 8 << 20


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


def _absent(value: object) -> bool:
    return value is None


def _unset(value: object) -> bool:
    return value is False


class UserReply(_Wire):
    status: ReplyStatus
    values: dict[str, JsonValue]
    # The Host does not have the Agent, so it did nothing: the one answer that lets the caller
    # ask another Host.
    not_hosted: bool = Field(default=False, exclude_if=_unset)


class _PeerRosterRequest(_Wire):
    ingress: HostID


class PeerDirectoryRequest(_PeerRosterRequest):
    focus: RosterFocus | None = Field(default=None, exclude_if=_absent)
    # Ask about this one Agent only, by UUID or alias.
    target: Annotated[UUID, Field(strict=False)] | int | None = Field(
        default=None, exclude_if=_absent
    )


class PeerSubtreeRequest(_PeerRosterRequest):
    """One host's request for the descendants of some Agents that another host runs."""

    roots: Annotated[tuple[UUID, ...], Field(min_length=1)]


class PeerBirthsRequest(_PeerRosterRequest):
    """Who created these Agents, asked of every host: the reader does not know which has them."""

    agents: Annotated[tuple[UUID, ...], Field(min_length=1)]


class PeerBirthsReply(_Wire):
    node: HostID
    births: dict[UUID7, UUID7 | None]
    """The creator of each asked Agent this host knows of, and of those above it; None for none."""


class PeerNotificationsRequest(_PeerRosterRequest):
    """One host's request for another known host's local notification snapshot."""


class PeerNotificationsReply(_Wire):
    node: HostID
    notifications: tuple[Notification, ...]

    @model_validator(mode="after")
    def ordered_notifications(self) -> Self:
        _ = NotificationSnapshot(notifications=self.notifications, unavailable_hosts=())
        return self
