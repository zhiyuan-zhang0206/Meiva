import logging
from collections.abc import Callable, Hashable, Iterable, Sequence
from datetime import UTC
from hashlib import sha256
from typing import Protocol, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import LiveNodeID
from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.domain.peer_contract.trust import canonical_json
from meiva_meta_harness.host.net.read_snapshot import PeerRead

_log = logging.getLogger(__name__)


class AmbiguousAgentAliasError(ValueError):
    def __init__(self, alias: int, candidates: Sequence[str]) -> None:
        self.alias = alias
        self.candidates = tuple(sorted(set(candidates)))
        super().__init__(
            f"Alias {alias} is ambiguous across multiple agents: {', '.join(self.candidates)}; address by UUID."
        )


class DirectoryUnavailableError(ConnectionError):
    """A missing answer prevents a conclusive directory lookup."""


class SilentHostsError(DirectoryUnavailableError):
    """These Hosts gave no answer, so nothing can be concluded about them."""

    def __init__(self, hosts: tuple[str, ...]) -> None:
        self.hosts = hosts
        super().__init__(f"Unavailable hosts: {', '.join(hosts)}")


def one_per_key[Item](
    items: Iterable[Item],
    *,
    key: Callable[[Item], Hashable],
    content: Callable[[Item], str],
    what: str,
    freshness: Callable[[Item], str] | None = None,
) -> list[Item]:
    """One item per key, in first-seen order, for what two Hosts both claim.

    The freshest wins, then the one whose content digests highest: the same choice on every
    Host, in any order, whatever the Hosts are called. Differing claims are logged."""
    kept: dict[Hashable, tuple[tuple[str, str], Item]] = {}
    for item in items:
        found, text = key(item), content(item)
        ranked = (
            ("" if freshness is None else freshness(item), sha256(text.encode()).hexdigest()),
            item,
        )
        previous = kept.get(found)
        if previous is None:
            kept[found] = ranked
            continue
        if previous[0] != ranked[0]:
            _log.warning("Two Hosts claim the %s %s; showing one", what, found)
        if ranked[0] > previous[0]:
            kept[found] = ranked
    return [item for _, item in kept.values()]


def roster_freshness(row: RosterAgent) -> str:
    moment = row.last_active_at
    return "" if moment is None else moment.astimezone(UTC).isoformat(timespec="microseconds")


class HostDirectorySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    node: LiveNodeID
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

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class ReadPeerDirectory(Protocol):
    async def snapshot(self) -> PeerRead[HostDirectorySnapshot]: ...

    async def find(self, target: UUID | int) -> RosterAgent | None:
        """The row of the first peer that claims the Agent; None when every peer answered and
        none does, else `SilentHostsError`."""
        ...
