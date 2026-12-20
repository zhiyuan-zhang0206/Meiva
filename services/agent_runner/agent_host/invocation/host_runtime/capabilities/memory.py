# meiva:note
# Semantic recall for the host's `memory_search` capability. The memory-search service is a vector
# store: it ranks rows against a query vector, not text. So the host embeds the query with the
# same EmbeddingGemma server the indexer used (the index only answers inside that embedding
# space), asks the service for the nearest chunks, and restores each hit's passage, title and
# tags from the note file. Any unavailability (no embedding configuration, a dead server, an
# index in another space, nothing readable) returns None so the caller falls back to the local
# Markdown scan.

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import httpx
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from base.api_contracts.memory_search import clean_memory_path
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.port_table import DEFAULT_MEMORY_SEARCH_URI
from base.packages.docs.notes import parse_note
from services.derived.memory_indexer.backends.base import EMBEDDING_SPACE_HEADER, INDEX_API_PREFIX
from services.derived.memory_indexer.chunking import chunk_text
from services.derived.memory_indexer.embeddings.base import EmbeddingAPIError
from services.derived.memory_indexer.embeddings.embeddinggemma import (
    EmbeddingGemmaConfig,
    EmbeddingGemmaProvider,
)

_log = logging.getLogger(__name__)
_RAW_JSON = TypeAdapter(object)

_PASSAGE_CHARS = 1200
API_KEY_ENV = "MEIVA_EMBEDDINGGEMMA_API_KEY"


@dataclass(frozen=True, slots=True)
class EmbeddingLocator:
    endpoint: str
    model: str
    revision: str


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
# The embedding server locator the host's argv carries, or None when none of its flags is set.
# The host parses the three flags at boot and passes the value to `semantic_memory` explicitly;
# a partial triple fails fast instead of silently disabling semantic recall.
def embedding_locator(
    *, endpoint: str | None, model: str | None, revision: str | None
) -> EmbeddingLocator | None:
    resolved_endpoint = None if endpoint is None or not endpoint.strip() else endpoint.strip()
    resolved_model = None if model is None or not model.strip() else model.strip()
    resolved_revision = None if revision is None or not revision.strip() else revision.strip()
    if resolved_endpoint is None and resolved_model is None and resolved_revision is None:
        return None
    if resolved_endpoint is None or resolved_model is None or resolved_revision is None:
        raise ValueError(
            "host embedding locator flags must name --embedding-endpoint, --embedding-model "
            "and --embedding-revision together"
        )
    return EmbeddingLocator(resolved_endpoint, resolved_model, resolved_revision)


# meiva:note
# The semantic recall target of this host, or None when the embedding server is not configured.
# The service address is the host bootstrap's `memory_search_uri` or the local default port;
# the locator is explicit launch data and the bearer token comes from the host credentials file,
# so host and indexer agree on the vector space by construction.
def semantic_memory(
    configured_uri: str | None,
    *,
    locator: EmbeddingLocator | None,
    api_key: str | None = None,
) -> SemanticMemory | None:
    if locator is None:
        return None
    try:
        embedding = EmbeddingGemmaConfig(locator.endpoint, locator.model, locator.revision, api_key)
    except ValueError as exc:
        _log.warning("Semantic memory search disabled: %s", exc)
        return None
    uri = configured_uri or DEFAULT_MEMORY_SEARCH_URI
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
        "description": (note.description or "") if note is not None else "",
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


# meiva:note
# The local Markdown scan and the legacy text-search service call, the fallbacks of semantic recall.
def _extract_markdown_title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        line_s = line.strip()
        if line_s.startswith("# "):
            return line_s[2:].strip() or fallback
    return fallback


def _extract_snippet(text: str, lower_text: str, stripped: str, terms: list[str]) -> str:
    idx = lower_text.find(stripped)
    if idx < 0:
        idx = next((pos for term in terms if (pos := lower_text.find(term)) >= 0), -1)
    if idx < 0:
        return text[:240].strip()
    return text[max(0, idx - 60) : min(len(text), idx + 180)].strip()


def _score_memory_file(
    root: Path, candidate: Path, stripped: str, terms: list[str]
) -> tuple[float, str, dict[str, object]] | None:
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
        rel_path = resolved.relative_to(root).as_posix()
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lower_text, lower_path = text.lower(), rel_path.lower()
    score = (5.0 if stripped in lower_text else 0.0) + (4.0 if stripped in lower_path else 0.0)
    score += sum(
        (2.0 if t in lower_text else 0.0) + (3.0 if t in lower_path else 0.0) for t in terms
    )
    if score <= 0.0:
        return None
    hit: dict[str, object] = {
        "path": rel_path,
        "title": _extract_markdown_title(text, resolved.stem),
        "score": score,
        "snippet": _extract_snippet(text, lower_text, stripped, terms),
    }
    return (score, rel_path, hit)


def memory_search_local(
    memory_root: Path | None, query: str, *, k: int = 5
) -> list[dict[str, object]]:
    if memory_root is None or not memory_root.is_dir():
        return []
    root = memory_root.resolve()
    stripped = query.strip().lower()
    if not stripped:
        return []
    terms = [term for term in stripped.split() if term]
    scored = [
        item
        for candidate in sorted(root.rglob("*.md"))
        if (item := _score_memory_file(root, candidate, stripped, terms)) is not None
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:k]]


async def search_memory(
    memory_root: Path | None,
    memory_search_uri: str | None,
    query: str,
    *,
    k: int = 5,
    http_client: httpx.AsyncClient | None = None,
    semantic: SemanticMemory | None = None,
) -> list[dict[str, object]]:
    if semantic is not None:
        ranked = await semantic_search(semantic, memory_root, query, k=k)
        if ranked is not None:
            return ranked
    if memory_search_uri:
        url = f"{memory_search_uri.rstrip('/')}/search"
        try:
            if http_client is not None:
                resp = await http_client.post(url, json={"query": query, "k": k})
            else:
                async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
                    resp = await client.post(url, json={"query": query, "k": k})
            if resp.status_code == 200:
                parsed = _RAW_JSON.validate_json(resp.content)
                if is_object_dict(parsed):
                    raw_items = parsed.get("results")
                    if raw_items is None:
                        raw_items = parsed.get("hits")
                    if is_object_list(raw_items):
                        return [dict(entry) for entry in raw_items[:k] if is_object_dict(entry)]
        except (httpx.HTTPError, OSError, ValueError) as exc:
            _log.debug("Memory search service fallback to local scan: %s", type(exc).__name__)
    return await asyncio.to_thread(memory_search_local, memory_root, query, k=k)


def read_memory_note(memory_root: Path | None, raw_path: str) -> dict[str, object]:
    cleaned = clean_memory_path(raw_path)
    posix = PurePosixPath(cleaned)
    if memory_root is None:
        raise LookupError("Shared memory vault is not configured on this host")
    root = memory_root.resolve()
    candidate = root / posix
    if candidate.is_symlink():
        raise PermissionError("memory_read refuses symlinked paths outside the vault")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise LookupError(f"Memory note not found: {posix.as_posix()}") from None
    if not resolved.is_relative_to(root):
        raise PermissionError("memory_read path traverses outside the shared memory vault")
    if not resolved.is_file():
        raise LookupError(f"Memory note is not a file: {posix.as_posix()}")
    content = resolved.read_text(encoding="utf-8")
    return {
        "path": resolved.relative_to(root).as_posix(),
        "content": content,
        "size_bytes": len(content.encode("utf-8")),
    }
