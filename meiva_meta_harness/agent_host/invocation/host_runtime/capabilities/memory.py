# meiva:note
# Client for the fleet-level `memory-search` service and the local Vault note reader.
#
# Searches issue a single-hop `POST /v1/search_text` call (no client-side query embedding and no
# legacy `/search` fallback), over-fetching up to `k * 2` hits so stale or missing notes can be
# dropped after verifying the local Vault file's SHA-256 `content_hash`. On timeout, missing
# configuration, unreachability, non-200 status, or malformed responses, search skips cleanly and
# returns `[]` with a structured warning — there is no silent fallback to local keyword scanning.

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from base.agents.prompt.memory_chunking import chunk_text
from base.api_contracts.memory_search import (
    INDEX_API_PREFIX,
    MEMORY_SEARCH_MAX_K,
    clean_memory_path,
    memory_content_hash,
)
from base.embeddings.client import EmbeddingGemmaConfig
from base.host.env.port_table import DEFAULT_MEMORY_SEARCH_URI
from base.packages.docs.notes import parse_note

_log = logging.getLogger(__name__)

_PASSAGE_CHARS = 1200
DEFAULT_SEARCH_TIMEOUT_S = 3.0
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
    timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S
    transport: httpx.AsyncBaseTransport | None = None
    cluster_token: str | None = field(default=None, repr=False)


class _Hit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    path: str
    content_hash: str
    kind: str
    chunk_idx: int
    score: float


class _SearchTextResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    hits: tuple[_Hit, ...]
    embedding_space: str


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


def semantic_memory(
    configured_uri: str | None,
    *,
    locator: EmbeddingLocator | None,
    api_key: str | None = None,
    cluster_token: str | None = None,
) -> SemanticMemory | None:
    if locator is None:
        return None
    try:
        embedding = EmbeddingGemmaConfig(locator.endpoint, locator.model, locator.revision, api_key)
    except ValueError as exc:
        _log.warning("Semantic memory search disabled: %s", exc)
        return None
    uri = configured_uri or DEFAULT_MEMORY_SEARCH_URI
    return SemanticMemory(uri.rstrip("/"), embedding, cluster_token=cluster_token)


def _skip_warning(reason: str, **fields: object) -> None:
    _log.warning(
        "memory_search skipped (reason=%s)",
        reason,
        extra={"event": "memory_search_skipped", "reason": reason, **fields},
    )


def _row(
    root: Path, hit: _Hit, *, embedding_space: str
) -> tuple[dict[str, object] | None, str | None]:
    try:
        rel = clean_memory_path(hit.path)
    except ValueError:
        return None, "invalid_path"
    candidate = root / PurePosixPath(rel)
    if candidate.is_symlink():
        return None, "symlink"
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None, "missing"
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None, "outside_vault"
    try:
        content = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, "unreadable"
    if memory_content_hash(content) != hit.content_hash:
        return None, "stale_hash"
    passage = chunk_text(content, hit.kind, hit.chunk_idx)
    if passage is None:
        return None, "missing_chunk"
    note = parse_note(content, rel)
    return (
        {
            "path": rel,
            "title": note.title if note is not None else resolved.stem,
            "description": (note.description or "") if note is not None else "",
            "score": hit.score,
            "snippet": passage[:_PASSAGE_CHARS].strip(),
            "tags": list(note.tags) if note is not None else [],
            "content_hash": hit.content_hash,
            "embedding_space": embedding_space,
        },
        None,
    )


def _headers(cluster_token: str | None) -> dict[str, str]:
    if cluster_token:
        return {"Authorization": f"Bearer {cluster_token}"}
    return {}


async def _post_search_text(
    url: str,
    *,
    query: str,
    request_k: int,
    headers: dict[str, str],
    timeout_s: float,
    http_client: httpx.AsyncClient | None,
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.Response:
    payload = {"query": query, "k": request_k}
    if http_client is not None:
        return await http_client.post(url, json=payload, headers=headers, timeout=timeout_s)
    async with httpx.AsyncClient(timeout=timeout_s, trust_env=False, transport=transport) as client:
        return await client.post(url, json=payload, headers=headers)


def _resolve_target(
    memory_search_uri: str | None,
    semantic: SemanticMemory | None,
    cluster_token: str | None,
    timeout_s: float,
) -> tuple[str | None, str | None, float, httpx.AsyncBaseTransport | None]:
    if semantic is not None:
        token = cluster_token if cluster_token is not None else semantic.cluster_token
        return semantic.uri, token, semantic.timeout_s, semantic.transport
    uri = memory_search_uri.rstrip("/") if memory_search_uri else None
    return uri, cluster_token, timeout_s, None


async def _fetch_search_text(
    url: str,
    *,
    query: str,
    request_k: int,
    headers: dict[str, str],
    timeout_s: float,
    http_client: httpx.AsyncClient | None,
    transport: httpx.AsyncBaseTransport | None,
) -> _SearchTextResponse | None:
    try:
        resp = await _post_search_text(
            url,
            query=query,
            request_k=request_k,
            headers=headers,
            timeout_s=timeout_s,
            http_client=http_client,
            transport=transport,
        )
    except httpx.TimeoutException:
        _skip_warning("timeout", timeout_s=timeout_s)
        return None
    except (httpx.HTTPError, OSError) as exc:
        _skip_warning("unreachable", error=type(exc).__name__)
        return None
    if resp.status_code != 200:
        _skip_warning("http_status", status_code=resp.status_code)
        return None
    try:
        return _SearchTextResponse.model_validate_json(resp.content)
    except (ValidationError, ValueError) as exc:
        _skip_warning("invalid_response", error=type(exc).__name__)
        return None


def _materialize_hits(
    memory_root: Path, parsed: _SearchTextResponse, *, k: int
) -> list[dict[str, object]]:
    root = memory_root.resolve()
    rows: list[dict[str, object]] = []
    dropped: dict[str, int] = {}
    for hit in parsed.hits:
        row, drop_reason = _row(root, hit, embedding_space=parsed.embedding_space)
        if row is not None:
            rows.append(row)
            if len(rows) >= k:
                break
        elif drop_reason is not None:
            dropped[drop_reason] = dropped.get(drop_reason, 0) + 1
    if dropped:
        _log.debug(
            "memory_search dropped %d stale/invalid hit(s): %s",
            sum(dropped.values()),
            dropped,
        )
    return rows


async def search_memory(
    memory_root: Path | None,
    memory_search_uri: str | None,
    query: str,
    *,
    k: int = 5,
    http_client: httpx.AsyncClient | None = None,
    semantic: SemanticMemory | None = None,
    cluster_token: str | None = None,
    timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S,
) -> list[dict[str, object]]:
    if not query.strip() or k <= 0:
        return []
    uri, effective_token, effective_timeout, transport = _resolve_target(
        memory_search_uri, semantic, cluster_token, timeout_s
    )
    if uri is None:
        _skip_warning("not_configured")
        return []
    if memory_root is None:
        _skip_warning("no_vault_root")
        return []
    parsed = await _fetch_search_text(
        f"{uri}{INDEX_API_PREFIX}/search_text",
        query=query,
        request_k=min(MEMORY_SEARCH_MAX_K, k * 2),
        headers=_headers(effective_token),
        timeout_s=effective_timeout,
        http_client=http_client,
        transport=transport,
    )
    if parsed is None:
        return []
    return _materialize_hits(memory_root, parsed, k=k)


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
