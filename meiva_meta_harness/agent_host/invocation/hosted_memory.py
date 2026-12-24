"""What the Host tells an input composer about one Agent's memory."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from base.api_contracts.host.host_capability_wire import AncestorRow, MemoryHit
from base.api_contracts.memory_search import MemoryContextBlock


class RecallSearch(Protocol):
    """A recall-purpose search of shared memory. Unavailable search answers with no hits."""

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
class HostedMemory:
    """Where one Agent's memory lives on this Host, its ancestor chain, and shared-memory search."""

    local_host: str
    shared_memory: Path
    ancestors: Callable[[], tuple[tuple[AncestorRow, Path | None], ...]]
    search: RecallSearch
