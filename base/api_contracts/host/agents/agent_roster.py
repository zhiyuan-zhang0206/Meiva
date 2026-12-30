# meiva:note
# One row of the user roster, the single definition its producer and every consumer share:
# a host's `/host-local/roster` builds its rows from it, a peer sends it on
# `/host-local/user-peer-directory`, and `meiva agents ls` reads `GET /api/agents` through it.
# An Agent with no number or no label is legal: `alias` and `label` are always present and null
# when unset. A row may carry more fields (an External MCP Agent's status, a host model); readers
# ignore them, so a host on a newer build can add one without breaking an older reader.

from base64 import b64decode, urlsafe_b64encode
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from pydantic import (
    UUID7,
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
)

from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.identity import birth_time, parse_agent_uuid
from base.api_contracts.runtime.events import AgentAlias, UnavailableHosts

DEFAULT_DIRECTORY_LIMIT = 100
type DirectorySearch = Annotated[str, Field(max_length=200)]
type DirectoryLimit = Annotated[int, Field(ge=1, le=200)]

# A place in the directory order: (last activity, UUID). The directory lists the largest first.
type DirectoryPosition = tuple[datetime, str]

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def directory_position(agent: UUID, last_active_at: datetime | None) -> DirectoryPosition:
    """An Agent with no recorded activity was last active when it was born."""
    return (birth_time(agent) if last_active_at is None else last_active_at), str(agent)


def encode_directory_cursor(position: DirectoryPosition) -> str:
    moment, agent = position
    text = f"{(moment - _EPOCH) // _MICROSECOND}:{agent}"
    return urlsafe_b64encode(text.encode("ascii")).decode("ascii")


def decode_directory_cursor(cursor: str) -> DirectoryPosition:
    """The position `encode_directory_cursor` wrote; any other text is refused."""
    try:
        text = b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True).decode("ascii")
        microseconds, _, agent = text.partition(":")
        position = _EPOCH + int(microseconds) * _MICROSECOND, str(parse_agent_uuid(agent))
    except (ValueError, OverflowError) as error:
        raise ValueError("cursor must be a next_cursor returned by list_agents") from error
    if encode_directory_cursor(position) != cursor:
        raise ValueError("cursor must be a next_cursor returned by list_agents")
    return position


def _checked_cursor(cursor: str) -> str:
    _ = decode_directory_cursor(cursor)
    return cursor


type DirectoryCursor = Annotated[str, Field(max_length=200), AfterValidator(_checked_cursor)]


class AgentDirectoryQuery(BaseModel):
    """Read peers with optional visibility, search, and an exclusive page cursor."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    display_to_user: bool | None = None
    query: DirectorySearch | None = None
    cursor: DirectoryCursor | None = None
    limit: DirectoryLimit | None = DEFAULT_DIRECTORY_LIMIT


class AgentDirectoryRow(BaseModel):
    """The UUID, numeric alias, and label by which peers know an agent."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    uuid: str
    alias: AgentAlias | None
    label: str | None


class AgentDirectoryPage[Total: int | None](BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    agents: tuple[AgentDirectoryRow, ...]
    next_cursor: str | None
    total: Total
    unavailable_hosts: UnavailableHosts


def _missing(value: object) -> bool:
    return value is None


class RosterPendingRuntime(BaseModel):
    """What an Agent runs on from its next turn: saved, and applied when the running turn ends."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True, hide_input_in_errors=True)

    harness: Annotated[Harness, Field(strict=False)]
    model: str | None
    reasoning_effort: str | None
    problem: str | None = Field(default=None, exclude_if=_missing)
    """Why it could not be applied yet; the Agent goes on with what it has."""


class RosterAgent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", strict=True, hide_input_in_errors=True)

    agent: Annotated[UUID7, Field(strict=False)]
    harness: Annotated[str, Field(min_length=1, max_length=64)]
    node: Annotated[str, Field(min_length=1, max_length=128)]
    display_to_user: bool
    """Whether the user sees the Agent now: their own hide or unhide, else the birth value."""
    alias: AgentAlias | None
    label: str | None
    last_active_at: Annotated[AwareDatetime, Field(strict=False)] | None
    """The newest activity its host has recorded; null when there is none."""
    has_workspace: bool | None = Field(default=None, exclude_if=_missing)
    """Whether the Agent has a workspace on its Host. Older peers may omit this."""
    pending_runtime: RosterPendingRuntime | None = Field(default=None, exclude_if=_missing)
    """Settings that are saved and apply when the running turn ends."""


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
