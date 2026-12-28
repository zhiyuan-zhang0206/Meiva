# meiva:note
# The embedding provider contract.
#
# One protocol (`EmbeddingProvider`), implemented by Gemini Embedding 2
# (`gemini-embedding-2`, 3072d). The indexer daemon takes its document-batch
# provider from `meiva_meta_harness.derived.memory_indexer.embeddings.gemini`;
# `memory-search` uses `base.embeddings.gemini.GeminiQueryEmbedder` directly
# for its async `POST /v1/search_text` query path.
#
# The provider is the single source of truth for the vector space. `dim`
# declares the row width (what every storage backend's schema must fit) and
# `fingerprint` identifies the semantic space uniquely — a provider switch
# changes the space even at the same dim, so the indexer records the
# fingerprint per index row and re-embeds any row whose fingerprint differs
# (see `meiva_meta_harness.derived.memory_indexer.daemon` and `backends.base`). Storage
# backends receive `dim` + `fingerprint` at construction via
# the indexer at startup, never by importing provider
# constants.

from __future__ import annotations

from typing import Protocol, TypeGuard

import numpy as np
from numpy.typing import NDArray

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of


class EmbeddingAPIError(RuntimeError):
    # meiva:note
    # An embedding provider call failed.
    #
    # The indexer daemon records the failure; a follow-up reconcile pass
    # retries the remaining dirty paths while keeping liveness beating.
    pass


def _is_vector(value: object) -> TypeGuard[NDArray[np.float32]]:
    return isinstance(value, np.ndarray) and value.ndim == 1


def row_vectors(matrix: np.ndarray) -> list[NDArray[np.float32]]:
    # meiva:note
    # Iterating or indexing an ndarray is typed Any; this splits an (N, dim)
    # matrix into its N row vectors, and refuses anything that is not a matrix.
    rows = object_of(list, matrix)
    if not is_object_list(rows):
        raise TypeError("embedding matrix must be iterable")
    vectors: list[NDArray[np.float32]] = []
    for row in rows:
        if not _is_vector(row):
            raise TypeError("embedding matrix must be two-dimensional")
        vectors.append(row)
    return vectors


def has_direction(vectors: np.ndarray) -> bool:
    """Whether every row can be ranked by cosine: its norm is finite and not zero."""
    norms = np.linalg.norm(vectors, axis=-1)
    return bool(np.all(np.isfinite(norms) & (norms > 0.0)))


class EmbeddingProvider(Protocol):
    """Embedding contract behind the memory index.

    Every implementation declares the vector space it produces (`dim`,
    `fingerprint`) and implements the indexer's document batch call:

    - `embed_batch` — the indexer daemon's document embeds
      (`RETRIEVAL_DOCUMENT` semantics); returns (N, dim) float32.

    A provider distinguishes document vs query task types internally
    (`RETRIEVAL_DOCUMENT` for indexing, `RETRIEVAL_QUERY` for search queries);
    the contract leaves the mapping to the implementation as long as the batch
    path embeds documents.

    The factory owns construction; callers only call.
    """

    name: str
    dim: int
    fingerprint: str

    def embed_batch(self, texts: list[str]) -> np.ndarray: ...
