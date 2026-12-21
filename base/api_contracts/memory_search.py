"""Memory capability vocabulary shared by the SDK, the gateway, MCP and the ranker."""

from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from typing import Annotated, Literal, NamedTuple

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

# meiva:note
# Why the query was issued. `recall`: passive recall, the query is the recent conversation
# (applies the raw cosine pre-gate before Stage-2 reranking). `search`: an agent's own
# `meiva.memory.search` call, the query is what the agent is looking for (skips the cosine
# pre-gate and proceeds directly to Stage-2 reranking).
MemorySearchPurpose = Literal["recall", "search"]


EXCLUDED_MEMORY_BASENAMES: tuple[str, ...] = ("MEMORY.md", "index.md")
"""Navigation basenames excluded from indexing, vector retrieval, and passive-recall context blocks."""

MEMORY_SEARCH_MAX_EXCLUDE = 800
"""Most paths one search request may exclude. Vector search filters excluded paths before
taking top-k candidates, so this bounds request size."""

MEMORY_SEARCH_MAX_K = 1000
"""Most notes one memory search request may ask for."""

MEMORY_SEARCH_MAX_CHUNKS_PER_PATH = 10
"""Most chunks per path one vector search request may return."""

MEMORY_SEARCH_MAX_PATH_CHARS = 1024
"""Longest memory-pool-relative path the index stores."""

MEMORY_CONTEXT_MAX_BLOCKS = 12
"""Most previously injected passive-recall blocks forwarded to Stage-2 reranking."""

MEMORY_CONTEXT_MAX_SNIPPET_CHARS = 1200
"""Most characters carried for one memory block or rerank candidate snippet."""

MEMORY_RERANK_MAX_CANDIDATES = 20
"""Most unique candidate documents sent to Stage-2 `gemini-decision-2` reranking."""

MEMORY_RERANK_DEFAULT_COSINE_PREGATE = 0.60
"""Default Stage-1 raw cosine similarity floor for `purpose == "recall"`."""


def memory_content_hash(text: str) -> str:
    """SHA-256 hex digest of UTF-8 note text shared by the indexer and search clients."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def clean_memory_path(raw_path: str) -> str:
    """The canonical vault-relative POSIX path accepted by memory read and index APIs."""
    cleaned = raw_path.strip()
    if (
        not cleaned
        or len(cleaned) > MEMORY_SEARCH_MAX_PATH_CHARS
        or cleaned.startswith(("/", "~"))
        or "\\" in cleaned
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
    ):
        raise ValueError("memory_read path must be a relative path inside the shared memory vault")
    segments = cleaned.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise ValueError("memory_read path must not traverse outside the shared memory vault")
    posix = PurePosixPath(*segments)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError("memory_read path must not traverse outside the shared memory vault")
    return posix.as_posix()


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


class MemoryContextBlock(BaseModel):
    """One previously injected passive-recall note block carried for Stage-2 deduplication."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    path: RelativeMemoryPath
    snippet: Annotated[str, Field(max_length=MEMORY_CONTEXT_MAX_SNIPPET_CHARS)]

    @field_validator("path")
    @classmethod
    def _reject_excluded_basename(cls, value: str) -> str:
        if PurePosixPath(value).name in EXCLUDED_MEMORY_BASENAMES:
            raise ValueError(
                f"context_blocks must not include navigation file {PurePosixPath(value).name!r}"
            )
        return value


class TextSearchRequest(BaseModel):
    """Stage-1 `POST /v1/search_text` request to the shared `memory-search` service."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    query: Annotated[str, Field(min_length=1, pattern=r"\S")]
    k: Annotated[int, Field(ge=1, le=MEMORY_SEARCH_MAX_K)] = 5
    chunks_per_path: Annotated[int, Field(ge=1, le=MEMORY_SEARCH_MAX_CHUNKS_PER_PATH)] = 1
    purpose: MemorySearchPurpose = "search"
    exclude: tuple[RelativeMemoryPath, ...] = Field(
        default=(), max_length=MEMORY_SEARCH_MAX_EXCLUDE
    )
    cosine_pregate: Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)] | None = None
    context_blocks: tuple[MemoryContextBlock, ...] = Field(
        default=(), max_length=MEMORY_CONTEXT_MAX_BLOCKS
    )


class RerankCandidate(BaseModel):
    """One materialized Stage-1 candidate document sent to Stage-2 reranking."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    path: RelativeMemoryPath
    description: str = ""
    snippet: Annotated[str, Field(max_length=MEMORY_CONTEXT_MAX_SNIPPET_CHARS)] = ""
    cosine: Annotated[float, Field(allow_inf_nan=False)]


class RerankRequest(BaseModel):
    """Stage-2 `POST /v1/rerank` request to the shared `memory-search` service."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    query: Annotated[str, Field(min_length=1, pattern=r"\S")]
    purpose: MemorySearchPurpose = "search"
    candidates: tuple[RerankCandidate, ...] = Field(
        min_length=1, max_length=MEMORY_RERANK_MAX_CANDIDATES
    )
    context_blocks: tuple[MemoryContextBlock, ...] = Field(
        default=(), max_length=MEMORY_CONTEXT_MAX_BLOCKS
    )


class RerankHit(BaseModel):
    """One Stage-2 reranked candidate carrying Decision 2 probability and raw cosine."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    path: RelativeMemoryPath
    score: Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
    cosine: Annotated[float, Field(allow_inf_nan=False)]


class RerankResponse(BaseModel):
    """Stage-2 `POST /v1/rerank` answer, ordered by Decision 2 probability descending."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    hits: tuple[RerankHit, ...]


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
    """One ranked chunk row returned by a top-k memory search.

    path: the vault-relative POSIX path stored in the index.
    kind: `KIND_DESC` or `KIND_BODY` — which row of the file scored best.
    chunk_idx: the row's index within its kind (always 0 for `KIND_DESC`).
    score: cosine similarity of the row to the query vector (higher is closer).
    content_hash: SHA-256 hex digest of the indexed file text for client freshness checks.
    """

    path: str
    kind: str
    chunk_idx: int
    score: float
    content_hash: str


def pk_of(path: str, kind: str, chunk_idx: int) -> str:
    """The single row key encoding (path, kind, chunk_idx).

    Backends key rows by one primary-key field, so the triple folds
    into a VARCHAR key joined with a unit separator — deterministic and
    reversible, unlike a hash. All chunk rows of one path share the `path`
    prefix, which is what delete-by-path keys on.
    """
    return f"{path}{_SEP}{kind}{_SEP}{chunk_idx}"
