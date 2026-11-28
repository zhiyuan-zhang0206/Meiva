from __future__ import annotations

import asyncio
import random
import subprocess
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from base.api_contracts.agent_contract import IndexerUnavailable
from base.api_contracts.usage import ReserveUsageReceipt, UsageReceiptSubmitter
from base.db import Database
from base.lm.catalog import ModelCatalog
from base.lm.factory import process_provider_keys
from base.packages.docs.notes import parse_note
from base.paths.scratch import ScratchSpace
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.http.config import (
    GatewayAppState,
    MemorySearchSettings,
    gateway_config,
    gateway_state,
    state_as,
)
from gateway.http.disconnect import run_until_disconnect
from gateway.http.model_catalog import require_model_catalog
from gateway.routers.memory_api import memory_plan
from gateway.schemas import (
    MemoryNoteResponse,
    MemoryRefreshResponse,
    MemorySearchRequest,
    MemorySearchResponse,
    MemorySearchResultItem,
)
from services.derived.memory_indexer import rerank
from services.derived.memory_indexer.backends.base import ChunkHit
from services.derived.memory_indexer.embeddings.base import EmbeddingProvider

router = APIRouter()


# meiva:note
# The search embedder, its concurrency gate and the unreadable-memory reports the app root builds;
# this directory's routes are their only readers, so it declares them. The embedder is absent when
# the model catalog failed to load, which `require_model_catalog` refuses first.
class MemoryAppState(GatewayAppState):
    memory_embedder: EmbeddingProvider
    memory_search_gate: asyncio.Semaphore
    memory_unreadable_reports: rerank.UnreadableReports


# meiva:note
# The report set the search endpoint fills: one per process, owned by the app that builds
# it (see `app.state.memory_unreadable_reports`), never module state — a module-level set
# is the ambient-container shape the structure gate rejects.
def unreadable_reports() -> rerank.UnreadableReports:
    return rerank.UnreadableReports()


def build_search_gate(max_concurrency: int) -> asyncio.Semaphore:
    # meiva:link gateway/routers/docs/memory.md
    return asyncio.Semaphore(max_concurrency)


# meiva:note
# The query embedder every search shares: the configured provider holding the root's catalog.
# The root builds it once when the catalog loaded, so an unknown `embedding_backend` fails the
# start instead of every search.
# meiva:link gateway/routers/docs/memory.md
def build_embedder(
    settings: MemorySearchSettings,
    catalog: ModelCatalog,
    *,
    now: Callable[[], datetime],
    rng: random.Random,
    submit_receipt: UsageReceiptSubmitter | None = None,
    reserve_receipt: ReserveUsageReceipt | None = None,
) -> EmbeddingProvider:
    from services.derived.memory_indexer.embeddings import factory

    return factory.get_provider(
        settings.embedding_backend,
        catalog=catalog,
        timeout_s=settings.embedding_timeout,
        api_key=settings.api_key,
        embeddinggemma_config=settings.embeddinggemma_config,
        now=now,
        rng=rng,
        submit_receipt=submit_receipt,
        reserve_receipt=reserve_receipt,
    )


@asynccontextmanager
async def _bounded_semaphore(semaphore: asyncio.Semaphore, budget: float) -> AsyncGenerator[None]:
    # meiva:link gateway/routers/docs/memory.md
    try:
        await asyncio.wait_for(semaphore.acquire(), timeout=budget)
    except TimeoutError as exc:
        raise IndexerUnavailable(f"memory search concurrency gate busy after {budget:g}s") from exc
    try:
        yield
    finally:
        semaphore.release()


async def _backend_topk(
    database: Database,
    query_vector: np.ndarray,
    k: int,
    backend_deadline: float,
    dim: int,
    fingerprint: str,
    inputs: MemorySearchSettings,
    *,
    chunks_per_path: int = 1,
) -> list[ChunkHit]:
    # meiva:link gateway/routers/docs/memory.md
    from services.derived.memory_indexer.backends import factory

    return await factory.get_backend(
        inputs.backend,
        database=database,
        dim=dim,
        fingerprint=fingerprint,
        uri=inputs.uri,
    ).search_topk_async(query_vector, k, timeout=backend_deadline, chunks_per_path=chunks_per_path)


@router.post(
    "/api/memory/search",
    response_model=MemorySearchResponse,
    dependencies=[Depends(deny_isolated_result_read)],
    description=(
        "Search the memory pool; return the `k` notes most relevant to the query,\n"
        "each with the chunk that matched and a relevance score.\n"
        "\n"
        "Two stages. Vector search finds up to two top-matching chunks of the closest\n"
        "`memory_rerank_candidates` notes; a decision model then judges up to\n"
        "`memory_rerank_candidates` candidate chunks against the query, deduplicates by\n"
        "path keeping each note's highest-scoring chunk, and orders the response by the\n"
        "probability that the chunk is relevant (`score`). No text is generated on this path.\n"
        "\n"
        "One search issues at most that many decision requests, whatever `k` is: `k` above the\n"
        "candidate count returns the candidates. Notes in `exclude` are dropped from the vector\n"
        "candidates before ranking and take no slot. The ranking stops, and its unanswered requests\n"
        "are cancelled, when the client disconnects or the deadline passes (the gateway's own, or\n"
        "the request's `deadline_seconds` when that is shorter).\n"
        "\n"
        "Paths are relative to the memory root of the gateway's consolidated checkout\n"
        "(`~/.meiva/gateway/vault/memory/` on a combined unit); the SDK caller prepends `meiva.memory.SHARED_PATH` to\n"
        "reconstruct the absolute path. fs-neutral so gateway fs (e.g.\n"
        "/Users/x) and agent-runner fs (/home/y) being different still works.\n"
        "\n"
        "Only the gateway hosts the search backend (numpy by default), so\n"
        "this endpoint always runs on the gateway; agent-runner SDK calls reach this\n"
        "handler via the gateway URL they were configured with (CF Tunnel /\n"
        "private network) and never enter via a local agent-runner gateway\n"
        "(agent-runners run no gateway process).\n"
        "\n"
        "Raises:\n"
        "    IndexerUnavailable: embedder API / search backend unreachable, the\n"
        "        decision model failed, or the search exceeded its deadline (wire 503).\n"
        "        The deadline is the timer that fires first: the vector backend's own\n"
        "        timeout is that deadline plus a configured grace."
    ),
)
async def post_memory_search(request: Request, body: MemorySearchRequest) -> MemorySearchResponse:
    # meiva:link gateway/routers/docs/memory.md
    inputs = gateway_config(request).memory_search
    catalog = require_model_catalog(request)
    provider = state_as(request, MemoryAppState).memory_embedder
    plan = memory_plan.search_plan(
        deadlines=memory_plan.Deadlines(
            configured_s=inputs.deadline,
            requested_s=body.deadline_seconds,
            backend_grace_s=inputs.backend_deadline_grace,
        ),
        rerank_candidates=inputs.rerank_candidates,
        exclude=body.exclude,
    )
    try:
        async with asyncio.timeout(plan.deadlines.request_s):
            ranked = await run_until_disconnect(
                _search_and_rank(request, body, provider, inputs, plan, catalog),
                request.is_disconnected,
            )
    except TimeoutError as exc:
        raise IndexerUnavailable(
            f"memory search exceeded its {plan.deadlines.request_s:g}s deadline"
        ) from exc
    if ranked is None:
        return MemorySearchResponse(results=[])
    return MemorySearchResponse(
        results=[
            MemorySearchResultItem(
                path=item.path,
                description=item.description,
                tags=item.tags,
                score=item.score,
                chunk=item.chunk,
            )
            for item in ranked
        ]
    )


async def _search_and_rank(
    request: Request,
    body: MemorySearchRequest,
    provider: EmbeddingProvider,
    inputs: MemorySearchSettings,
    plan: memory_plan.SearchPlan,
    catalog: ModelCatalog,
) -> list[rerank.RankedChunk]:
    hits = await _vector_candidates(request, body, provider, inputs, plan)
    return await rerank.rerank(
        body.query,
        hits,
        purpose=body.purpose,
        model=inputs.rerank_model,
        catalog=catalog,
        keys=await asyncio.to_thread(
            process_provider_keys,
            catalog,
            environ=gateway_state(request).gateway_process.config.process_environment(),
        ),
        k=body.k,
        limit=plan.limit,
        exclude=plan.exclude,
        memory_root=gateway_state(request).gateway_config.memory_root,
        reports=state_as(request, MemoryAppState).memory_unreadable_reports,
        now=gateway_state(request).clock.now,
    )


async def _vector_candidates(
    request: Request,
    body: MemorySearchRequest,
    provider: EmbeddingProvider,
    inputs: MemorySearchSettings,
    plan: memory_plan.SearchPlan,
) -> list[ChunkHit]:
    # meiva:link gateway/routers/docs/memory.md
    from services.derived.memory_indexer.embeddings.base import EmbeddingAPIError

    gate = state_as(request, MemoryAppState).memory_search_gate
    try:
        async with _bounded_semaphore(gate, inputs.acquire_timeout):
            query_vector = await provider.embed_query_async(body.query)
    except IndexerUnavailable:
        raise
    except EmbeddingAPIError as exc:
        raise IndexerUnavailable(f"embed query failed: {exc}") from exc

    try:
        async with _bounded_semaphore(gate, inputs.acquire_timeout):
            return await _backend_topk(
                gateway_state(request).db,
                query_vector,
                plan.vector_count,
                plan.deadlines.backend_s,
                provider.dim,
                provider.fingerprint,
                inputs,
                chunks_per_path=plan.chunks_per_path,
            )
    except IndexerUnavailable:
        raise
    except Exception as exc:
        raise IndexerUnavailable(f"memory search backend failed: {exc}") from exc


@router.post(
    "/api/memory/refresh",
    response_model=MemoryRefreshResponse,
    description=(
        "Fast-forward the gateway memory checkout to the consolidated pool.\n"
        "\n"
        "The gateway indexes `main`; once the pool's per-machine branches are\n"
        "merged into `main`, calling this pulls those changes into the local checkout\n"
        "(fast-forward only). The memory indexer re-embeds the changed files on its\n"
        "next patrol (15 minutes by default). Returns the HEAD sha after the pull.\n"
        "\n"
        "This runs only on the gateway (the gateway + memory checkout live\n"
        "there); a runner reaches it via its configured gateway URL.\n"
        "\n"
        "`pull_main` shells out to git (network-bound fetch against the memory\n"
        "remote): it must run OFF the event loop, or a slow/dead remote blocks the\n"
        "whole gateway until the watchdog kills it (P2 #2102: the 2026-09-10\n"
        "04:06-04:35 watchdog kill loop). `asyncio.to_thread` — the same hop the\n"
        "memory indexer uses for its own pull."
    ),
)
async def post_memory_refresh(request: Request) -> MemoryRefreshResponse:
    # meiva:note
    # Refresh updates the same captured memory_root that the app reads. Its keep-local and track-branch values are the ones the gateway was built with. Git runs off the ASGI event loop so another request can complete while a refresh waits.
    # meiva:link gateway/routers/docs/memory.md
    from base.deploy.git import memory_repo

    config = gateway_config(request)
    head = await asyncio.to_thread(
        memory_repo.pull_main,
        root=config.memory_root.parent,
        keep_local=config.memory_pool.keep_local,
        branch=config.memory_pool.track_branch,
    )
    return MemoryRefreshResponse(head=head)


@router.get(
    "/api/memory/note",
    response_model=MemoryNoteResponse,
    description=(
        "Return one parsed memory note by its **relative** path (sans frontmatter).\n"
        "\n"
        "`path` is a memory-pool-relative markdown path as the graph carries it\n"
        "(e.g. `health/user-health-overview.md`). Resolved inside the memory root\n"
        "only — traversal (`..`, absolute paths) is rejected with 404 rather than\n"
        "leaking filesystem structure. A file that is not a note (no/invalid\n"
        "frontmatter) is not a note either: 404. The response carries the parsed\n"
        "fields plus the markdown body with the YAML frontmatter already stripped."
    ),
)
def get_memory_note(request: Request, path: str) -> MemoryNoteResponse:
    # meiva:note
    # A note path must resolve inside memory_root to a readable Markdown note. Absolute paths, traversal, null bytes, missing files and invalid frontmatter share the 404 surface rather than exposing filesystem errors.
    # meiva:link gateway/routers/docs/memory.md
    root = gateway_state(request).gateway_config.memory_root.resolve()
    rel = Path(path)
    if rel.is_absolute() or rel.suffix != ".md":
        raise HTTPException(status_code=404, detail="memory note not found")

    try:
        candidate = (root / rel).resolve()
        candidate.relative_to(root)
        if not candidate.is_file():
            raise FileNotFoundError
        text = candidate.read_text(encoding="utf-8")
    except (ValueError, OSError, UnicodeDecodeError):
        raise HTTPException(status_code=404, detail="memory note not found") from None
    note = parse_note(text, rel.with_suffix("").as_posix())
    if note is None:
        raise HTTPException(status_code=404, detail="memory note not found")
    return MemoryNoteResponse(
        path=note.rel + ".md",
        title=note.title,
        description=note.description,
        tags=list(note.tags),
        timestamp=note.timestamp,
        meiva_agent=note.meiva_agent,
        meiva_machine=note.meiva_machine,
        body=note.body,
    )


@router.get(
    "/api/memory/pool",
    response_class=Response,
    description=(
        "Download the consolidated memory pool as a git bundle.\n"
        "\n"
        "Serves the request-owned memory checkout on `main` as a\n"
        "`git bundle` of HEAD (full real ancestry, so a bootstrapped machine branch\n"
        "is a true descendant of `main` and converges cleanly when a memory remote\n"
        "is configured later). A fresh agent-runner whose memory remote is not\n"
        "configured (a headless remote runner, no GitHub credentials) fetches this over its\n"
        "gateway URL and clones it as its initial pool, so the shared index and\n"
        "notes reach its agents without GitHub. Untracked machine-local paths\n"
        "(`.cache`, `.githooks`, …) never ride a bundle — git only carries the\n"
        "tracked tree. Sits behind the normal Bearer/session middleware like every\n"
        "/api route. `X-Pool-Head` carries the checkout's HEAD sha so the receiver\n"
        "can verify what it cloned is the advertised snapshot."
    ),
)
def get_memory_pool(request: Request) -> Response:
    root = gateway_state(request).gateway_config.memory_root.parent
    if not (root / ".git").is_dir():
        raise HTTPException(status_code=404, detail="gateway memory pool not initialized")
    try:
        head, data = _build_pool_bundle(root, scratch=gateway_state(request).scratch)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(status_code=500, detail=f"memory pool bundle failed: {e}") from e
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "X-Pool-Head": head,
            "Content-Disposition": 'attachment; filename="memory-pool.bundle"',
        },
    )


def _build_pool_bundle(root: Path, *, scratch: ScratchSpace) -> tuple[str, bytes]:
    from base.host.proc import run_bounded

    with scratch.make(prefix="memory-pool-bundle-") as bundle_dir:
        bundle_path = bundle_dir / "pool.bundle"
        result: subprocess.CompletedProcess[str] = run_bounded(
            ["git", "-C", str(root), "bundle", "create", str(bundle_path), "HEAD"],
            timeout=60.0,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise HTTPException(
                status_code=500,
                detail=f"git bundle create failed: {(result.stderr or '').strip()[:200]}",
            )
        rev_parse: subprocess.CompletedProcess[str] = run_bounded(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            timeout=30.0,
            capture_output=True,
            text=True,
        )
        head = rev_parse.stdout.strip()
        return head, bundle_path.read_bytes()


async def recall_for_suggestion(request: Request, query: str) -> str:
    # meiva:note
    # Read at most three memory excerpts within the composer's short recall budget.
    from base.log import logger

    try:
        result = await post_memory_search(
            request,
            MemorySearchRequest(
                query=query[:4000],
                k=3,
                purpose="recall",
                deadline_seconds=3,
            ),
        )
        return "\n".join(f"Memory {item.path}: {item.chunk[:1200]}" for item in result.results)
    except (IndexerUnavailable, TimeoutError):
        logger.opt(exception=True).warning("Reply suggestion memory recall unavailable")
        return "Memory recall unavailable; do not infer missing preferences."
