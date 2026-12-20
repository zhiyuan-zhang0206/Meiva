"""Memory capability vocabulary shared by the SDK, the gateway, MCP and the ranker."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal, NamedTuple

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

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


def clean_memory_path(raw_path: str) -> str:
    """The vault-relative path `memory_read` accepts, or a refusal."""
    cleaned = raw_path.strip()
    if not cleaned or cleaned.startswith(("/", "~")) or "\\" in cleaned:
        raise ValueError("memory_read path must be a relative path inside the shared memory vault")
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError("memory_read path must not traverse outside the shared memory vault")
    return cleaned


type RelativeMemoryPath = Annotated[str, Field(min_length=1), AfterValidator(clean_memory_path)]


class MemorySearchQuery(BaseModel):
    """MCP `memory_search` query: one text search of the shared pool."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    query: Annotated[str, Field(min_length=1, pattern=r"\S")]
    k: Annotated[int, Field(ge=1, le=50)] = 5


class MemorySearchResult(BaseModel):
    """MCP `memory_search` answer: the echoed query and its ranked rows."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    query: str
    results: tuple[dict[str, object], ...]


class MemoryReadQuery(BaseModel):
    """MCP `memory_read` query: one vault-relative note path."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    path: RelativeMemoryPath


class MemoryReadResult(BaseModel):
    """MCP `memory_read` answer: one note's canonical path, content and size."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    path: str
    content: str
    size_bytes: int


EMBEDDING_SPACE_HEADER = "x-meiva-embedding-space"
INDEX_API_PREFIX = "/v1"

KIND_DESC = "desc"
"""kind value for the frontmatter-description row of a file."""
KIND_BODY = "body"
"""kind value for a body-chunk row of a file."""

# Unit separator — cannot appear in filesystem paths, so (path, kind, idx)
# round-trips through the folded pk unambiguously.
_SEP = "\x1f"


class ChunkHit(NamedTuple):
    """The best-scoring chunk row of one file in a top-k search.

    path: the file path as stored in the index.
    kind: `KIND_DESC` or `KIND_BODY` — which row of the file scored best.
    chunk_idx: the row's index within its kind (always 0 for `KIND_DESC`).
    score: cosine similarity of the row to the query vector (higher is closer).
    """

    path: str
    kind: str
    chunk_idx: int
    score: float


def pk_of(path: str, kind: str, chunk_idx: int) -> str:
    """The single row key encoding (path, kind, chunk_idx).

    Backends key rows by one primary-key field, so the triple folds
    into a VARCHAR key joined with a unit separator — deterministic and
    reversible, unlike a hash. All chunk rows of one path share the `path`
    prefix, which is what delete-by-path keys on.
    """
    return f"{path}{_SEP}{kind}{_SEP}{chunk_idx}"
