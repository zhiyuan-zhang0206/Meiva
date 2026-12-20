# meiva:note
# One row of the user roster, the single definition its producer and every consumer share:
# a host's `/host-local/roster` builds its rows from it, a peer sends it on
# `/host-local/user-peer-directory`, and `meiva agents ls` reads `GET /api/agents` through it.
# An Agent with no number or no label is legal: `alias` and `label` are always present and null
# when unset. A row may carry more fields (an External MCP Agent's status, a host model); readers
# ignore them, so a host on a newer build can add one without breaking an older reader.

from collections.abc import Callable, Iterator, Sequence
from typing import Annotated

from pydantic import UUID7, BaseModel, ConfigDict, Field, ValidationError

from base.api_contracts.runtime_event import UnavailableHosts

from .runtime_event import LegacyAgentAlias

DEFAULT_DIRECTORY_LIMIT = 100
type DirectorySearch = Annotated[str, Field(max_length=200)]
type DirectoryLimit = Annotated[int, Field(ge=1, le=200)]


class AgentDirectoryQuery(BaseModel):
    """Read peers with optional visibility, search, and an exclusive alias cursor."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    display_to_user: bool | None = None
    query: DirectorySearch | None = None
    before_alias: Annotated[int, Field(gt=0)] | None = None
    limit: DirectoryLimit | None = DEFAULT_DIRECTORY_LIMIT


class AgentDirectoryRow(BaseModel):
    """The UUID, numeric alias, and label by which peers know an agent."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    uuid: str
    alias: LegacyAgentAlias | None
    label: str | None


class AgentDirectoryPage[Total: int | None](BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    agents: tuple[AgentDirectoryRow, ...]
    next_cursor: LegacyAgentAlias | None
    total: Total
    unavailable_hosts: UnavailableHosts


class RosterAgent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", strict=True, hide_input_in_errors=True)

    agent: Annotated[UUID7, Field(strict=False)]
    harness: Annotated[str, Field(min_length=1, max_length=64)]
    node: Annotated[str, Field(min_length=1, max_length=128)]
    display_to_user: bool
    alias: LegacyAgentAlias | None
    label: str | None


class AgentRosterEnvelope[Row](BaseModel):
    """`GET /api/agents`: every Agent in the cluster, and the peers that did not answer."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    agents: tuple[Row, ...]
    unavailable_hosts: UnavailableHosts


class AgentRoster(AgentRosterEnvelope[RosterAgent]):
    pass


def read_roster_rows(
    rows: Sequence[object], report: Callable[[str], None]
) -> Iterator[tuple[int, RosterAgent]]:
    for index, raw in enumerate(rows):
        try:
            row = RosterAgent.model_validate(raw)
        except ValidationError as error:
            report(f"skipped roster row {index + 1}: {error}")
        else:
            yield index, row
