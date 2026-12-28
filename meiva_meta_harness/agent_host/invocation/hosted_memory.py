"""What the Host tells an input composer about one Agent's memory."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from base.api_contracts.host.ancestor_wire import AncestorLayer
from base.api_contracts.host.host_capability_wire import MemoryHit
from base.api_contracts.memory_search import MemoryContextBlock


class RecallSearch(Protocol):
    """A recall-purpose search of shared memory.

    Unavailable search answers with no hits, and one that times out does so once `deadline_s` has
    passed. Memory Recall tells an outage by that wait.
    """

    async def __call__(
        self,
        query: str,
        *,
        k: int,
        exclude: tuple[str, ...],
        context_blocks: tuple[MemoryContextBlock, ...],
        deadline_s: float,
    ) -> tuple[MemoryHit, ...]: ...


@dataclass(frozen=True, slots=True)
class UnreadableAncestor:
    """An ancestor whose memory could not be read because its Host did not answer."""

    uuid: UUID
    host: str | None
    """The Host that holds it, when the walk knew which Host to ask."""


@dataclass(frozen=True, slots=True)
class AncestorChain:
    """What one walk up the effective parents found: the readable layers, nearest first, and the
    ancestor at which the walk lost its Host, when it did."""

    layers: tuple[AncestorLayer, ...] = ()
    unreadable: tuple[UnreadableAncestor, ...] = ()


def first_unreadable(chain: AncestorChain) -> UnreadableAncestor | None:
    return None if not chain.unreadable else chain.unreadable[0]


class AncestorWalker(Protocol):
    """The read up the effective parents across Hosts: the Host that holds an Agent answers the
    consecutive layers it holds, and the walk crosses to another Host only for a parent above
    them."""

    async def chain(
        self, agent: UUID, *, levels: int, max_body_chars: int, deadline_s: float
    ) -> AncestorChain: ...


@dataclass(frozen=True, slots=True)
class HostedMemory:
    """Where one Agent's memory lives on this Host, its ancestors' memory, and shared-memory
    search."""

    local_host: str
    shared_memory: Path
    ancestors: Callable[[], Awaitable[AncestorChain]]
    search: RecallSearch
