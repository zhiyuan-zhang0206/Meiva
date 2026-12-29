# meiva:note
# Two-stage client for the fleet-level `memory-search` service and local Vault note reader.
#
# Stage 1 issues `POST /v1/search_text` to embed the query with `gemini-embedding-2` and retrieve
# up to Top-20 fresh unique candidate documents (after `exclude`, navigation basename filtering,
# and local SHA-256 `content_hash` verification).
#
# Stage 2 issues a single `POST /v1/rerank` call so `memory-search` reranks candidates with
# `gemini-decision-2` using its centralized `GEMINI_API_KEY`. On timeout, missing configuration,
# unreachability, non-200 status, or malformed responses, search skips cleanly and returns `[]`
# with a structured warning — there is no silent fallback to cosine scores or keyword scanning.

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from base.agents.prompt.memory_chunking import chunk_text
from base.api_contracts.host.capabilities.memory_search import (
    EXCLUDED_MEMORY_BASENAMES,
    INDEX_API_PREFIX,
    MEMORY_RERANK_MAX_CANDIDATES,
    MEMORY_SEARCH_MAX_K,
    MemoryContextBlock,
    MemorySearchPurpose,
    RerankCandidate,
    RerankRequest,
    RerankResponse,
    clean_memory_path,
    memory_content_hash,
)
from base.packages.docs.notes import parse_note
from mmhr.agent_host.invocation.composer.inherited_blocks import extract_inherit_body

_log = logging.getLogger(__name__)

_PASSAGE_CHARS = 1200
DEFAULT_SEARCH_TIMEOUT_S = 10.0


# meiva:note
# Where shared memory lives and how to reach the memory-search sidecar: the pool root, the
# sidecar's text-search address, and the embedding-space target of semantic search.
@dataclass(frozen=True, slots=True)
class MemoryAccess:
    root: Path | None
    search_uri: str | None = None
    semantic: SemanticMemory | None = None
    http_client: httpx.AsyncClient | None = None
    cluster_token: str | None = field(default=None, repr=False)
    timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S


# meiva:note
# The body of one ancestor's `memory/INHERIT.md`: frontmatter stripped, at most one character
# over `max_body_chars` so the reader can see it was clipped; None when there is no file.
def inherit_body(path: Path, *, max_body_chars: int) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning("[standing-context] unreadable memory file %s: %s", path, exc)
        return None
    body = extract_inherit_body(text)
    return body[: max_body_chars + 1] if body else None


async def search_memory_with_deadline(
    memory: MemoryAccess,
    query: str,
    *,
    k: int,
    purpose: MemorySearchPurpose = "search",
    exclude: Collection[str] = (),
    context_blocks: Sequence[MemoryContextBlock] = (),
    deadline_s: float | None = None,
) -> list[dict[str, object]]:
    """Search shared memory; raises `TimeoutError` when `deadline_s` passes first."""
    search = search_memory(
        memory.root,
        memory.search_uri,
        query,
        k=k,
        purpose=purpose,
        exclude=exclude,
        context_blocks=context_blocks,
        http_client=memory.http_client,
        semantic=memory.semantic,
        cluster_token=memory.cluster_token,
        timeout_s=memory.timeout_s,
    )
    try:
        async with asyncio.timeout(deadline_s):
            rows = await search
    except TimeoutError:
        _skip_warning("deadline_timeout")
        raise
    return [row for row in rows if row.get("path") not in exclude][:k]


@dataclass(frozen=True)
class SemanticMemory:
    uri: str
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


def semantic_memory(
    configured_uri: str | None,
    *,
    timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S,
    cluster_token: str | None = None,
) -> SemanticMemory | None:
    if configured_uri is None or not configured_uri.strip():
        return None
    return SemanticMemory(
        configured_uri.strip().rstrip("/"),
        timeout_s=timeout_s,
        cluster_token=cluster_token,
    )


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
    if PurePosixPath(rel).name in EXCLUDED_MEMORY_BASENAMES:
        return None, "excluded_basename"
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
            "cosine": hit.score,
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


async def _post_json(
    url: str,
    *,
    payload: dict[str, object],
    headers: dict[str, str],
    timeout_s: float,
    http_client: httpx.AsyncClient | None,
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.Response:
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
    payload: dict[str, object],
    headers: dict[str, str],
    timeout_s: float,
    http_client: httpx.AsyncClient | None,
    transport: httpx.AsyncBaseTransport | None,
) -> _SearchTextResponse | None:
    try:
        resp = await _post_json(
            url,
            payload=payload,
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


async def _fetch_rerank(
    url: str,
    *,
    request: RerankRequest,
    headers: dict[str, str],
    timeout_s: float,
    http_client: httpx.AsyncClient | None,
    transport: httpx.AsyncBaseTransport | None,
) -> RerankResponse | None:
    try:
        resp = await _post_json(
            url,
            payload=request.model_dump(mode="json"),
            headers=headers,
            timeout_s=timeout_s,
            http_client=http_client,
            transport=transport,
        )
    except httpx.TimeoutException:
        _skip_warning("rerank_timeout", timeout_s=timeout_s)
        return None
    except (httpx.HTTPError, OSError) as exc:
        _skip_warning("rerank_unreachable", error=type(exc).__name__)
        return None
    if resp.status_code != 200:
        _skip_warning("rerank_http_status", status_code=resp.status_code)
        return None
    try:
        return RerankResponse.model_validate_json(resp.content)
    except (ValidationError, ValueError) as exc:
        _skip_warning("rerank_invalid_response", error=type(exc).__name__)
        return None


def _materialize_hits(
    memory_root: Path,
    parsed: _SearchTextResponse,
    *,
    max_candidates: int,
    exclude: Collection[str],
) -> list[dict[str, object]]:
    root = memory_root.resolve()
    excluded_paths = frozenset(exclude)
    seen_paths: set[str] = set()
    rows: list[dict[str, object]] = []
    dropped: dict[str, int] = {}
    for hit in parsed.hits:
        row, drop_reason = _row(root, hit, embedding_space=parsed.embedding_space)
        if row is None:
            if drop_reason is not None:
                dropped[drop_reason] = dropped.get(drop_reason, 0) + 1
            continue
        rel = str(row["path"])
        if rel in excluded_paths or rel in seen_paths:
            continue
        seen_paths.add(rel)
        rows.append(row)
        if len(rows) >= max_candidates:
            break
    if dropped:
        _log.debug(
            "memory_search dropped %d stale/invalid hit(s): %s",
            sum(dropped.values()),
            dropped,
        )
    return rows


def _to_rerank_candidate(row: dict[str, object]) -> RerankCandidate:
    cosine = row["cosine"]
    if isinstance(cosine, bool) or not isinstance(cosine, int | float):
        raise TypeError(f"candidate cosine must be numeric, got {cosine!r}")
    return RerankCandidate(
        path=str(row["path"]),
        description=str(row["description"]),
        snippet=str(row["snippet"]),
        cosine=float(cosine),
    )


def _apply_rerank(
    rows: Sequence[dict[str, object]],
    reranked: RerankResponse,
    *,
    k: int,
) -> list[dict[str, object]]:
    by_path = {str(row["path"]): row for row in rows}
    ordered: list[dict[str, object]] = []
    for hit in reranked.hits:
        row = by_path.get(hit.path)
        if row is None:
            _skip_warning("rerank_invalid_response", error="unknown_path")
            return []
        ordered.append({**row, "score": hit.score, "cosine": hit.cosine})
        if len(ordered) >= k:
            break
    return ordered


def _stage1_payload(query: str, *, k: int, exclude: Collection[str]) -> dict[str, object]:
    stage1_k = min(MEMORY_SEARCH_MAX_K, max(MEMORY_RERANK_MAX_CANDIDATES, k) * 2)
    return {"query": query, "k": stage1_k, "exclude": sorted(set(exclude))}


async def search_memory(
    memory_root: Path | None,
    memory_search_uri: str | None,
    query: str,
    *,
    k: int = 5,
    purpose: MemorySearchPurpose = "search",
    exclude: Collection[str] = (),
    context_blocks: Sequence[MemoryContextBlock] = (),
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
    headers = _headers(effective_token)
    parsed = await _fetch_search_text(
        f"{uri}{INDEX_API_PREFIX}/search_text",
        payload=_stage1_payload(query, k=k, exclude=exclude),
        headers=headers,
        timeout_s=effective_timeout,
        http_client=http_client,
        transport=transport,
    )
    if parsed is None or not parsed.hits:
        return []
    candidates = _materialize_hits(
        memory_root,
        parsed,
        max_candidates=MEMORY_RERANK_MAX_CANDIDATES,
        exclude=exclude,
    )
    if not candidates:
        return []
    rerank_request = RerankRequest(
        query=query,
        purpose=purpose,
        candidates=tuple(_to_rerank_candidate(row) for row in candidates),
        context_blocks=tuple(context_blocks),
    )
    reranked = await _fetch_rerank(
        f"{uri}{INDEX_API_PREFIX}/rerank",
        request=rerank_request,
        headers=headers,
        timeout_s=effective_timeout,
        http_client=http_client,
        transport=transport,
    )
    if reranked is None:
        return []
    return _apply_rerank(candidates, reranked, k=k)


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
