"""Validation of SDK process state and peer agent identities."""

from __future__ import annotations

from uuid import UUID

from base.api_contracts.runtime.agent.identity import (
    InvalidAgentIdentityError,
    parse_agent_uuid,
    try_parse_agent_alias,
)
from base.host.boundary.arguments import coerce_typed
from meiva.sdk_surface import STATE_KEY, UPDATE_KEY, meiva_module


def set_state(value: object) -> None:
    if value is None:
        raise TypeError("meiva.state cannot be None")
    meiva_module().__dict__[STATE_KEY] = value


def set_state_update(value: object) -> None:
    meiva_module().__dict__[UPDATE_KEY] = value


def peer_target(value: object, name: str) -> int | UUID:
    if isinstance(value, str | UUID):
        try:
            return parse_agent_uuid(value)
        except InvalidAgentIdentityError:
            if isinstance(value, str) and (alias := try_parse_agent_alias(value)) is not None:
                return alias
            raise
    return coerce_typed(value, name, int)
