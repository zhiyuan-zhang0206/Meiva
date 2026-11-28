# meiva:note
# Second stage of memory search: a decision model ranks the chunks vector search found.
#
# Vector search is a wide, cheap first pass: it returns up to two best-matching chunks per file,
# and proximity in embedding space is only a proxy for "is worth reading". This stage restores the
# text of every candidate chunk from the note file (with the same split rules the indexer used)
# and asks a decision model, once per candidate, a recall-first yes/no question chosen by the
# search's purpose: whether that note could help the agent (`recall`, `search`). Results are
# ordered by the probability of "yes" and deduplicated by path so each file appears at most once
# with its highest-scoring chunk. No text is generated anywhere on this path.
#
# A search ranks at most `limit` candidate chunks (the configured candidate count), however many
# results the caller asked for: the cost of one search is fixed by configuration, not by its
# arguments. Excluded notes are dropped before they are read or ranked, and do not take a slot.
#
# One request per candidate, each with its own state (the query plus that one note) and a single
# yes/no question, is the shape the score threshold of passive recall uses; requests run
# concurrently up to `MAX_CONCURRENT_DECISIONS`, and cancelling the search cancels the requests
# still running.
#
# A failed decision call raises `IndexerUnavailable` with the cause: there is no fallback to vector
# order, because a silent downgrade would hide a broken ranking behind plausible-looking results.

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from loguru import logger

from base.api_contracts.agent_contract import IndexerUnavailable
from base.api_contracts.memory_search import MemorySearchPurpose
from base.lm.catalog import ModelCatalog
from base.lm.catalog.decide.types import TRUE, DecisionError, YesNo
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.decision.call import decide
from base.packages.docs.notes import parse_note
from services.derived.memory_indexer.backends.base import ChunkHit
from services.derived.memory_indexer.chunking import chunk_text, split_note
from services.derived.memory_indexer.rerank_plan import (
    pair_state_text,
    top_unique_indices,
    unit_probability,
)

# meiva:note
# `llm_usage.usage_kind` of the decision calls per purpose, so rerank spend is separable from
# chat spend.
USAGE_KINDS: dict[MemorySearchPurpose, str] = {
    "recall": "memory_rerank",
    "search": "memory_rerank",
}

MAX_CONCURRENT_DECISIONS = 50
"""Decision requests in flight at once for one search. Matched to the default of 50 candidates so
every request goes out in a single concurrent wave without adding latency; the cap only bites when
`memory_rerank_candidates` is raised above 50."""

# meiva:note
# Recall-first questions per purpose (2026-11-29): prefer surfacing any potentially helpful or
# borderline-relevant rule, constraint, prior decision, or background context over missing it, and
# answer No only for clearly unrelated notes.
_QUESTIONS: dict[MemorySearchPurpose, YesNo] = {
    "recall": YesNo(
        question=(
            "Could reading this memory note excerpt help the agent handle the latest messages "
            "well? Include any rule, ruling, constraint, procedure, prior decision, precedent, "
            "or background context that might be relevant to the current task."
        ),
        true_if=(
            "Yes: the note could plausibly help with the current task, rules, constraints, "
            "prior decisions, or background context (prefer recalling a potentially helpful or "
            "borderline-relevant note over missing an important precedent or rule)."
        ),
        false_if=(
            "No: the note is clearly unrelated to the conversation's topic, domain, and work."
        ),
    ),
    "search": YesNo(
        question=(
            "Could this memory note excerpt help with what the agent is searching for, given "
            "the query and context? Include any relevant information, rule, constraint, "
            "procedure, prior decision, precedent, or useful background."
        ),
        true_if=(
            "Yes: the note could plausibly help answer or inform the search query (prefer "
            "recalling a potentially helpful note over missing relevant context or precedent)."
        ),
        false_if="No: the note is clearly unrelated to the search query.",
    ),
}

_STATE_TEMPLATES: dict[MemorySearchPurpose, tuple[str, str]] = {
    "recall": (
        "Recent conversation of an AI agent (most recent last):",
        "Candidate memory note:",
    ),
    "search": (
        "Search query the agent issued against its memory notes:",
        "Candidate memory note:",
    ),
}
"""Per purpose, the lead-in of the query and the lead-in of the candidate note in the state."""


class RankedChunk(NamedTuple):
    """One candidate after ranking.

    path: note path relative to the memory pool root.
    score: probability (0..1) that the chunk is relevant to the query.
    chunk: the chunk's text, as the indexer split it.
    description: the note's frontmatter description, empty when it has none.
    tags: the note's frontmatter tags.
    """

    path: str
    score: float
    chunk: str
    description: str
    tags: list[str]


@dataclass(frozen=True)
class Candidate:
    path: str
    chunk: str
    description: str
    tags: list[str]


# ── the decision-model contract (the only code that touches base.lm.decision.call) ──


async def ask_relevance(
    model: str,
    state: str,
    question: YesNo,
    *,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    usage_kind: str,
    now: Callable[[], datetime],
) -> float:
    """Probability of "yes" to `question` about `state`, from one decision call."""
    try:
        decisions = await decide(
            model,
            state,
            {"relevant": question},
            catalog=catalog,
            keys=keys,
            usage_kind=usage_kind,
            source="memory_search",
            now=now,
        )
    except DecisionError as exc:
        logger.warning(
            "memory rerank failed with decision model {model}: {err}", model=model, err=repr(exc)
        )
        raise IndexerUnavailable(f"memory rerank failed ({model}): {exc}") from exc
    return unit_probability(decisions["relevant"].probability(TRUE))


# ── candidates ──


def _pool_relative(path: str, root: Path) -> tuple[Path, str]:
    """The resolved file of an index path and its path relative to the pool root.

    An index path outside the pool keeps the path as stored.
    """
    file = Path(path).resolve()
    try:
        return file, str(file.relative_to(root))
    except ValueError:
        return file, path


# meiva:note
# One report per unreadable path per process. Passive recall runs a search every agent
# turn, so without this a note that keeps ranking in the top hits warns on every turn for
# as long as it stays unreadable, and the line never carries new information after the
# first. The set is injected rather than held here: the gateway owns one instance for the
# process, and `load_candidates` never invents one, so a caller that wants no suppression
# passes a fresh instance. Keys are resolved paths, so two pools holding a same-named note
# each report theirs; two searches racing on one file can each report it once. This set only
# decides whether a search logs, never what it counts: a search still reports how many
# candidates it skipped, so the line never understates what it ranked out.
class UnreadableReports:
    def __init__(self) -> None:
        self._paths: set[str] = set()

    def first(self, path: str) -> bool:
        if path in self._paths:
            return False
        self._paths.add(path)
        return True


def load_candidates(
    hits: Sequence[ChunkHit],
    memory_root: Path,
    exclude: Collection[str],
    limit: int,
    reports: UnreadableReports,
) -> list[Candidate]:
    """Restore the chunk text of the first `limit` hits that are not excluded.

    An excluded hit is passed over before its file is read. A hit whose file is gone,
    unreadable, or no longer produces that chunk is skipped too: the index lags the pool by
    seconds to minutes, and a row the file no longer has cannot be judged. Neither takes one of
    the `limit` slots, so the next-closest hit fills it.
    """
    root = memory_root.resolve()
    candidates: list[Candidate] = []
    skipped = 0
    fresh: dict[str, tuple[str, BaseException]] = {}
    parsed_cache: dict[Path, tuple[str, str, list[str]]] = {}
    seen_chunks: set[tuple[str, str, int]] = set()
    for hit in hits:
        if len(candidates) == limit:
            break
        file, rel = _pool_relative(hit.path, root)
        if rel in exclude:
            continue
        chunk_key = (rel, hit.kind, hit.chunk_idx)
        if chunk_key in seen_chunks:
            continue
        cached = parsed_cache.get(file)
        if cached is None:
            try:
                content = file.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            except (OSError, UnicodeDecodeError) as exc:
                skipped += 1
                key = str(file)
                if reports.first(key):
                    fresh.setdefault(key, (rel, exc))
                continue
            note = parse_note(content, file.name)
            desc, _ = split_note(content)
            cached = (content, desc or "", list(note.tags) if note else [])
            parsed_cache[file] = cached
        content, description, tags = cached
        chunk = chunk_text(content, hit.kind, hit.chunk_idx)
        if chunk is None:
            continue
        seen_chunks.add(chunk_key)
        candidates.append(Candidate(rel, chunk, description, list(tags)))
    if fresh:
        first_rel, first_exc = next(iter(fresh.values()))
        logger.warning(
            "memory_search rerank skipped {n} candidate note(s) it could not read; "
            "they are ranked out of this search: {first}",
            n=skipped,
            first=f"{first_rel}: {first_exc!r}",
            event="memory_search_rerank",
        )
    return candidates


def pair_state(query: str, candidate: Candidate, purpose: MemorySearchPurpose) -> str:
    """The state shown to the decision model for one (query, candidate chunk) pair."""
    query_header, note_header = _STATE_TEMPLATES[purpose]
    return pair_state_text(
        query,
        path=candidate.path,
        description=candidate.description,
        chunk=candidate.chunk,
        query_header=query_header,
        note_header=note_header,
    )


# ── entry point ──


async def _score_all(
    model: str,
    states: list[str],
    question: YesNo,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    usage_kind: str,
    now: Callable[[], datetime],
) -> list[float]:
    """One request per state, at most `MAX_CONCURRENT_DECISIONS` at once; the first failure
    cancels the rest and is raised as itself."""
    permits = asyncio.Semaphore(MAX_CONCURRENT_DECISIONS)

    async def score(state: str) -> float:
        async with permits:
            return await ask_relevance(
                model,
                state,
                question,
                catalog=catalog,
                keys=keys,
                usage_kind=usage_kind,
                now=now,
            )

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(score(state)) for state in states]
    except ExceptionGroup as failures:
        raise failures.exceptions[0] from None
    return [task.result() for task in tasks]


async def rerank(
    query: str,
    hits: Sequence[ChunkHit],
    *,
    purpose: MemorySearchPurpose,
    model: str,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    k: int,
    limit: int,
    exclude: Collection[str],
    memory_root: Path,
    reports: UnreadableReports,
    now: Callable[[], datetime],
) -> list[RankedChunk]:
    """Up to `k` distinct notes among the `limit` candidate chunks most worth reading for `query`,
    best first.

    `hits` come from vector search (up to two top chunks per file), closest first; the first
    `limit` of them that are not in `exclude` (pool-relative paths) are ranked, one decision
    request each, and then deduplicated by path keeping each note's highest-scoring chunk, so
    each file appears at most once and `k` above `limit` returns at most `limit` results. Raises
    `IndexerUnavailable` when the decision model cannot answer; an empty `hits`, or hits whose
    files are all gone or excluded, give [].
    """
    candidates = await asyncio.to_thread(
        load_candidates, hits, memory_root, exclude, limit, reports
    )
    if not candidates:
        return []
    states = [pair_state(query, candidate, purpose) for candidate in candidates]
    scores = await _score_all(
        model, states, _QUESTIONS[purpose], catalog, keys, USAGE_KINDS[purpose], now
    )
    ranked = top_unique_indices(scores, [candidate.path for candidate in candidates], k)
    return [
        RankedChunk(
            path=candidates[i].path,
            score=scores[i],
            chunk=candidates[i].chunk,
            description=candidates[i].description,
            tags=candidates[i].tags,
        )
        for i in ranked
    ]
