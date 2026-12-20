"""Desktop notification snapshot contract shared by the host and the app bridge."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import UUID7, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.runtime_event import UnavailableHosts

from .runtime_event import LegacyAgentAlias

type NotificationKind = Literal["question", "unread"]

MAX_NOTIFICATION_TAG_LENGTH = 128
MAX_NOTIFICATION_SUBJECT_LENGTH = 1024
MAX_NOTIFICATION_BODY_LENGTH = 1024


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class Notification(_Wire):
    """One on-screen notification, identified by a stable opaque tag."""

    tag: Annotated[str, Field(min_length=1, max_length=MAX_NOTIFICATION_TAG_LENGTH)]
    kind: NotificationKind
    agent: UUID7
    alias: LegacyAgentAlias | None
    subject: Annotated[str, Field(min_length=1, max_length=MAX_NOTIFICATION_SUBJECT_LENGTH)]
    body: Annotated[str, Field(max_length=MAX_NOTIFICATION_BODY_LENGTH)] | None


class NotificationSnapshot(_Wire):
    """The complete current notification set.

    Tags are unique and sorted so consecutive snapshots compare as one canonical
    value on the wire and in every client.
    """

    notifications: tuple[Notification, ...]
    unavailable_hosts: UnavailableHosts

    @model_validator(mode="after")
    def validate_tags(self) -> Self:
        tags = [notification.tag for notification in self.notifications]
        if len(tags) != len(set(tags)):
            raise ValueError("notification snapshot tags must be unique")
        if tags != sorted(tags):
            raise ValueError("notification snapshot must be sorted by tag")
        return self


def unread_tag(agent: UUID7) -> str:
    """The tag for one agent's unread-output notification."""
    return f"unread:{agent}"


def question_tag(agent: UUID7, question_id: int) -> str:
    """The tag for one open question of one agent."""
    return f"question:{agent}:{question_id}"
