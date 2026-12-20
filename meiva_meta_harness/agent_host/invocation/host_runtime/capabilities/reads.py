# meiva:note
# The read decisions of `HostCapabilityService`: which memory rows a search answers with, and the
# birth chain above an agent. The service shell runs the search and reads the births.

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from base.api_contracts.host.host_capability_wire import MemoryHit

BORN_CHAIN_MAX_DEPTH = 64


class _MemoryRow(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    path: str = Field(min_length=1)
    score: float
    snippet: str
    description: str = ""
    tags: tuple[str, ...] = ()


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
            )
        )
        if len(hits) == k:
            break
    return tuple(hits)


# meiva:note
# How many rows to ask the search for so `k` remain once the excluded paths are dropped.
def memory_fetch_count(k: int, exclude: Collection[str]) -> int:
    return k + len(exclude)


# meiva:note
# The agents above `agent` in birth order, nearest first, from each agent's recorded birth
# parent. A chain longer than `BORN_CHAIN_MAX_DEPTH` or one that returns to an agent already on it
# is a corrupt record and raises instead of looping.
def ancestor_path(agent: UUID, parents: Mapping[UUID, UUID | None]) -> tuple[UUID, ...]:
    path: list[UUID] = []
    seen = {agent}
    current = parents.get(agent)
    while current is not None:
        if current in seen:
            raise ValueError(f"birth chain of {agent} returns to {current}")
        if len(path) == BORN_CHAIN_MAX_DEPTH:
            raise ValueError(f"birth chain of {agent} exceeds {BORN_CHAIN_MAX_DEPTH} ancestors")
        path.append(current)
        seen.add(current)
        current = parents.get(current)
    return tuple(path)
