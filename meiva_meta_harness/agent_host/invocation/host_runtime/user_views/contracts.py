from typing import Self
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, JsonValue, model_validator

from base.api_contracts.conversation.live_chat import (
    LiveOperations,
)
from base.api_contracts.runtime_event import ConfirmedSeq
from meiva_meta_harness.browser_http.contracts.user_capability import UserAction


class _LocalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class RosterFocus(_LocalRequest):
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


class ScopedUserCall(_LocalRequest):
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
