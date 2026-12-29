# meiva:note
# The Host-to-Host wire of the inherited-memory read. A Host asks the Host that holds an Agent for
# the consecutive layers on that Host, starting at the Agent and going up by the effective parent,
# each with its `memory/INHERIT.md` body, and for the parent above the last layer when it is on
# another Host. `layers` is empty when the answering Host does not hold the Agent.
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from base.api_contracts.runtime.events import AgentAlias

ANCESTOR_MEMORY_PEER_PATH = "/host-local/ancestor-memory-peer"
# The most layers one query asks for; a deeper chain is a corrupt record.
ANCESTOR_LEVELS_MAX = 64
# The most characters of one INHERIT.md body a reader may ask for.
ANCESTOR_BODY_CHARS_MAX = 100_000
# The most seconds one context window's or one nesting's read of the ancestor memory may take.
ANCESTOR_CHAIN_DEADLINE_S = 3.0


class AncestorQuery(BaseModel):
    """One read of the inherited memory above `agent`, answered by the Host that holds it."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    agent: UUID
    levels: Annotated[int, Field(ge=1, le=ANCESTOR_LEVELS_MAX)]
    max_body_chars: Annotated[int, Field(ge=1, le=ANCESTOR_BODY_CHARS_MAX)]
    sender_host: Annotated[str, Field(min_length=1, max_length=128)]


class AncestorLayer(BaseModel):
    """One layer of a chain, with the memory it shares in its `memory/INHERIT.md`."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    uuid: UUID
    alias: AgentAlias | None
    label: str | None
    host: str
    inherit_path: str | None
    """The absolute path of the layer's `memory/INHERIT.md` on its Host; null when unknown."""
    inherit_body: str | None
    """The body of that file, at most one character over the caller's `max_body_chars` so the
    caller can see it was clipped; null when there is no readable file."""


class AncestorReply(BaseModel):
    """The consecutive local layers starting at the asked Agent, and the parent above them."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    node: str
    layers: tuple[AncestorLayer, ...]
    next: UUID | None
    """The effective parent above the last layer when it is on another Host; null otherwise."""
