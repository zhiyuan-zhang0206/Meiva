"""Wire vocabulary of POST /api/memory/search, shared by the SDK client, the gateway and the ranker."""

from __future__ import annotations

from typing import Literal

# meiva:note
# Why the query was issued. `recall`: passive recall, the query is the recent conversation.
# `search`: an agent's own `meiva.memory.search` call, the query is what the agent is looking for.
# The ranker asks a different question for each.
MemorySearchPurpose = Literal["recall", "search"]


MEMORY_SEARCH_MAX_EXCLUDE = 800
"""Most paths one search request may exclude. Vector search is asked for the candidates plus
every excluded note, and the search service answers at most 1000 notes per query, so this plus
the largest `memory_rerank_candidates` (100) must stay within that."""

MEMORY_SEARCH_MAX_PATH_CHARS = 1024
"""Longest memory-pool-relative path the index stores."""
