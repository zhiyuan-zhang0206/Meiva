# meiva:note
# The read decisions of `HostCapabilityService`: which memory rows a search answers with, and the
# ancestors this Host can answer for. The service shell runs the search and reads the registry.

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from base.api_contracts.host.agents.ancestor_wire import ANCESTOR_LEVELS_MAX
from base.api_contracts.host.capabilities.host_capability_wire import MemoryHit


class _MemoryRow(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    path: str = Field(min_length=1)
    score: float
    snippet: str
    description: str = ""
    tags: tuple[str, ...] = ()
    cosine: float | None = None


# meiva:note
# The hits of one memory search in the socket's shape: at most `k` of the rows the search
# answered, in the order ranked. A row of another shape is a broken sidecar answer and raises.
def memory_hits(rows: Sequence[Mapping[str, object]], *, k: int) -> tuple[MemoryHit, ...]:
    hits: list[MemoryHit] = []
    for raw in rows:
        try:
            row = _MemoryRow.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(f"memory search answered a malformed row: {exc}") from exc
        hits.append(
            MemoryHit(
                path=row.path,
                description=row.description,
                tags=row.tags,
                score=row.score,
                chunk=row.snippet,
                cosine=row.cosine,
            )
        )
        if len(hits) == k:
            break
    return tuple(hits)


@dataclass(frozen=True, slots=True)
class LocalChain:
    """The consecutive layers on one Host starting at the asked Agent, and the parent above them."""

    agents: tuple[UUID, ...]
    next: UUID | None


# meiva:note
# `agent` and its consecutive parents on this Host, nearest first, at most `levels` layers.
# `parents` is each Agent's effective parent; `next` is the parent of the last layer when it is not
# on this Host. An Agent not on this Host has no layers; a cycle ends the walk with no next.
def local_ancestor_chain(
    agent: UUID,
    *,
    parents: Mapping[UUID, UUID],
    on_host: Collection[UUID],
    levels: int,
) -> LocalChain:
    wanted = min(levels, ANCESTOR_LEVELS_MAX)
    if agent not in on_host:
        return LocalChain((), None)
    chain: list[UUID] = []
    seen: set[UUID] = set()
    current: UUID | None = agent
    while (
        current is not None and len(chain) < wanted and current not in seen and current in on_host
    ):
        chain.append(current)
        seen.add(current)
        current = parents.get(current)
    following = None if current is None or current in seen or current in on_host else current
    return LocalChain(tuple(chain), following)
