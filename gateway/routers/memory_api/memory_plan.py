# meiva:note
# How big one memory search is: values in, the plan out.
#
# A search asks the vector index for `limit` files plus one per excluded note (an excluded note
# takes no slot), keeping up to `CHUNKS_PER_PATH` (2) top-matching chunks per file so long notes
# do not lose a relevant later section to an earlier chunk with slightly higher cosine similarity.
# Reranking caps total decision calls at `limit` and deduplicates back to one result per file. The
# search stops at the tighter of the gateway's deadline and the caller's; the backend's own
# timeout is that deadline plus a configured grace, so it is the backstop of the deadline rather
# than a peer of it. The endpoint in `memory.py` executes the plan.

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

__all__ = ["CHUNKS_PER_PATH", "Deadlines", "SearchPlan", "search_plan"]

CHUNKS_PER_PATH = 2


# meiva:note
# The time budget of one search: the gateway's own deadline, the caller's request deadline
# (None = none), and the grace that keeps the backend's own timeout clear of the deadline's
# timer. The request deadline is the tighter of the two; the backend's timeout is that plus the
# grace, so a loaded gateway never has both timers due in one scheduling turn — in that turn the
# backend's inner scope absorbs the cancellation and answers with its own message-less timeout
# instead of the message naming the deadline.
@dataclass(frozen=True)
class Deadlines:
    configured_s: float
    requested_s: float | None
    backend_grace_s: float

    @property
    def request_s(self) -> float:
        if self.requested_s is None:
            return self.configured_s
        return min(self.configured_s, self.requested_s)

    @property
    def backend_s(self) -> float:
        return self.request_s + self.backend_grace_s


# meiva:note
# The sizes and bounds of one search.
@dataclass(frozen=True)
class SearchPlan:
    deadlines: Deadlines
    limit: int
    vector_count: int
    exclude: frozenset[str]
    chunks_per_path: int = CHUNKS_PER_PATH


# meiva:note
# The plan for one search.
#
# `limit` is the candidate count: a `k` above it returns the candidates, and the number of
# decision requests never grows with `k`. The vector query is widened by the exclusion list so
# the excluded notes cost no candidate slot, and asks for up to `CHUNKS_PER_PATH` chunks per
# file so long notes are not masked by one slightly higher-cosine chunk.
def search_plan(
    *,
    deadlines: Deadlines,
    rerank_candidates: int,
    exclude: Collection[str],
) -> SearchPlan:
    excluded = frozenset(exclude)
    return SearchPlan(
        deadlines=deadlines,
        limit=rerank_candidates,
        vector_count=rerank_candidates + len(excluded),
        exclude=excluded,
        chunks_per_path=CHUNKS_PER_PATH,
    )
