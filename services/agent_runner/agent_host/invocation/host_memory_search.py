# meiva:note
# Semantic recall for the host's `memory_search` tool. The memory-search service is a vector
# store: it ranks rows against a query vector, not text. So the host embeds the query with the
# same EmbeddingGemma server the indexer used (the index only answers inside that embedding
# space), asks the service for the nearest chunks, and restores each hit's passage, title and
# tags from the note file. Any unavailability (no embedding configuration, a dead server, an
# index in another space, nothing readable) returns None so the caller falls back to the local
# Markdown scan.

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from base.packages.docs.notes import parse_note
from services.derived.memory_indexer.backends.base import EMBEDDING_SPACE_HEADER, INDEX_API_PREFIX
from services.derived.memory_indexer.chunking import chunk_text
from services.derived.memory_indexer.embeddings.base import EmbeddingAPIError
from services.derived.memory_indexer.embeddings.embeddinggemma import (
    EmbeddingGemmaConfig,
    EmbeddingGemmaProvider,
)

_log = logging.getLogger(__name__)

DEFAULT_MEMORY_SEARCH_URI = "http://127.0.0.1:19531"
_PASSAGE_CHARS = 1200
_ENDPOINT_ENV = "MEIVA_EMBEDDINGGEMMA_ENDPOINT"
_MODEL_ENV = "MEIVA_EMBEDDINGGEMMA_MODEL"
_REVISION_ENV = "MEIVA_EMBEDDINGGEMMA_REVISION"
_API_KEY_ENV = "MEIVA_EMBEDDINGGEMMA_API_KEY"
_URI_ENV = "MEIVA_MEMORY_SEARCH_URI"


@dataclass(frozen=True)
class SemanticMemory:
    uri: str
    embedding: EmbeddingGemmaConfig
    timeout_s: float = 3.0
    transport: httpx.AsyncBaseTransport | None = None


class _Hit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    path: str
    kind: str
    chunk_idx: int
    score: float


class _Hits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    hits: tuple[_Hit, ...]


# meiva:note
# The semantic recall target of this host, or None when the embedding server is not configured.
# The service address is the configured one, else the environment's, else the machine-local
# default port; the embedding locator comes from the same `MEIVA_EMBEDDINGGEMMA_*` names the
# indexer reads, so host and indexer agree on the vector space by construction.
def semantic_memory(
    environ: Mapping[str, str], configured_uri: str | None
) -> SemanticMemory | None:
    endpoint = environ.get(_ENDPOINT_ENV, "").strip()
    model = environ.get(_MODEL_ENV, "").strip()
    revision = environ.get(_REVISION_ENV, "").strip()
    if not (endpoint and model and revision):
        return None
    api_key = environ.get(_API_KEY_ENV, "").strip() or None
    try:
        embedding = EmbeddingGemmaConfig(endpoint, model, revision, api_key)
    except ValueError as exc:
        _log.warning("Semantic memory search disabled: %s", exc)
        return None
    uri = configured_uri or environ.get(_URI_ENV, "").strip() or DEFAULT_MEMORY_SEARCH_URI
    return SemanticMemory(uri.rstrip("/"), embedding)


def _row(root: Path, hit: _Hit) -> dict[str, object] | None:
    file = Path(hit.path).resolve()
    if not file.is_relative_to(root):
        return None
    try:
        content = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    passage = chunk_text(content, hit.kind, hit.chunk_idx)
    if passage is None:
        return None
    rel = file.relative_to(root).as_posix()
    note = parse_note(content, rel)
    return {
        "path": rel,
        "title": note.title if note is not None else file.stem,
        "score": hit.score,
        "snippet": passage[:_PASSAGE_CHARS].strip(),
        "tags": list(note.tags) if note is not None else [],
    }


async def semantic_search(
    memory: SemanticMemory, memory_root: Path | None, query: str, *, k: int
) -> list[dict[str, object]] | None:
    if memory_root is None or not query.strip():
        return None
    provider = EmbeddingGemmaProvider(
        memory.embedding, timeout_s=memory.timeout_s, transport=memory.transport
    )
    try:
        vector = await provider.embed_query_async(query)
        async with httpx.AsyncClient(
            timeout=memory.timeout_s, trust_env=False, transport=memory.transport
        ) as client:
            response = await client.post(
                f"{memory.uri}{INDEX_API_PREFIX}/search",
                json={"vector": vector.tolist(), "k": k},
                headers={EMBEDDING_SPACE_HEADER: provider.fingerprint},
            )
        if response.status_code != 200:
            _log.debug("Semantic memory search answered %s; using local scan", response.status_code)
            return None
        hits = _Hits.model_validate_json(response.content).hits
    except (EmbeddingAPIError, httpx.HTTPError, OSError, ValueError, ValidationError) as exc:
        _log.debug("Semantic memory search unavailable (%s); using local scan", type(exc).__name__)
        return None
    root = memory_root.resolve()
    rows = [row for hit in hits if (row := _row(root, hit)) is not None]
    return rows[:k] or None
