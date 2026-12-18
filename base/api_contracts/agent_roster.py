# meiva:note
# One row of the operator roster, the single definition its producer and every consumer share:
# a host's `/host-local/roster` builds its rows from it, a peer sends it on
# `/host-local/operator-peer-agents`, and `meiva agents ls` reads `GET /api/agents` through it.
# An Agent with no number or no label is legal: `alias` and `label` are always present and null
# when unset. A row may carry more fields (an External MCP Agent's status, a host model); readers
# ignore them, so a host on a newer build can add one without breaking an older reader.

from typing import Annotated

from pydantic import UUID7, BaseModel, ConfigDict, Field

from .live_chat import LiveGeneration
from .runtime_event import LegacyAgentAlias


class RosterAgent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    agent: UUID7
    generation: LiveGeneration
    harness: Annotated[str, Field(min_length=1, max_length=64)]
    node: Annotated[str, Field(min_length=1, max_length=128)]
    display_to_user: bool
    alias: LegacyAgentAlias | None
    label: str | None


class AgentRoster(BaseModel):
    """`GET /api/agents`: every Agent in the cluster, and the peers that did not answer."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    agents: tuple[RosterAgent, ...]
    incomplete_nodes: tuple[str, ...] = ()
