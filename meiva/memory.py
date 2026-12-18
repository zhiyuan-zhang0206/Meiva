"""Long-term notes with semantic search over shared memory.

Write free-form Markdown files with `meiva.files.write` or `meiva.files.edit`
under `SHARED_PATH` or `PERSONAL_PATH`. Dream consolidation handles organization
and metadata for shared notes.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import NamedTuple

import base.paths
from base.agents.incarnation.host_capability_wire import SearchMemory
from base.agents.incarnation.host_sdk import host_sdk_client
from meiva.sdk_surface import process_context
from meiva.sdk_surface.pure.render.const import const
from meiva.sdk_surface.validation import coerce_str, coerce_typed

__all_for_meiva__ = ["SHARED_PATH", "PERSONAL_PATH", "MemoryMatch", "search"]


_SHARED_PATH_DOC = """Root folder of shared notes. Its index is `MEMORY.md`.

Write a note with `meiva.files.write(meiva.memory.SHARED_PATH / "topic/name.md", text)`.
A result from `search` may refer to a note that is still syncing to this machine.
"""

_PERSONAL_PATH_DOC = """Root folder of your personal notes within your workspace. Its index is `MEMORY.md`.

Write a note with `meiva.files.write(meiva.memory.PERSONAL_PATH / "name.md", text)`.
The inheritance file is `INHERIT.md` in this folder.
"""


@functools.cache
def _documented_pool(path: Path) -> Path:
    return const(path, doc=_SHARED_PATH_DOC)


def __getattr__(name: str) -> Path:
    """`SHARED_PATH` and `PERSONAL_PATH`, resolved when read so the module never captures the home or
    the agent identity at import.

    An assignment (`memory.SHARED_PATH = ...`, the isolated-evaluation boot in
    `agent/process_boot.py`) creates a real attribute that shadows this hook.
    """
    if name not in ("SHARED_PATH", "PERSONAL_PATH"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    ctx = (
        process_context.current_context()
        if name == "SHARED_PATH"
        else process_context.ambient_context()
    )
    if ctx is None:
        raise AttributeError("meiva.memory.PERSONAL_PATH needs an established agent identity")
    host = host_sdk_client(ctx.environ or {})
    if name == "SHARED_PATH":
        if ctx.hosted_context is not None:
            return _documented_pool(ctx.hosted_context.shared_memory)
        fallback = None if host is None else ctx.require_user_home() / ".meiva"
        return _documented_pool(
            base.paths.memory_dir(home=ctx.require_meiva_home(), fallback_home=fallback)
        )
    if host is not None:
        return const(host.identity().workspace / "memory", doc=_PERSONAL_PATH_DOC)

    from meiva.sdk_surface.agent_identity import agent_id

    owner = agent_id(ctx)
    if owner is None:
        raise AttributeError("meiva.memory.PERSONAL_PATH needs an established agent identity")
    return const(ctx.agent_workspace(owner) / "memory", doc=_PERSONAL_PATH_DOC)


def pool_root() -> Path:
    """The pool root as `SHARED_PATH` reads: an assigned value wins, else the home's."""
    return globals().get("SHARED_PATH") or __getattr__("SHARED_PATH")


class MemoryMatch(NamedTuple):
    """One search result: a note and the passage of it that matched.

    path: absolute path of the note.
    description: the note's description; empty when it has none.
    tags: the note's tags, including its `type/<x>` tag.
    score: how relevant the passage is, higher first: the embedding similarity when the
        memory index answers, a term-match score when the machine falls back to scanning notes.
    chunk: the matched passage of the note, or its description line.
    """

    path: Path
    description: str
    tags: list[str]
    score: float
    chunk: str


def search_unwrapped(query: str, k: int = 5, *, timeout: float | None = None) -> list[MemoryMatch]:
    """Find shared memory notes relevant to a query.

    Return up to `k` matches, most relevant first. Each is judged on its best passage,
    so a high score means that passage is relevant, not that the whole note is. Matches
    are returned whatever their score; use `score` to decide how much weight a weak one
    deserves. `timeout` bounds the search in seconds (at most 15); omit it to let the host
    bound it."""
    query = coerce_str(query, "query")
    k = coerce_typed(k, "k", int)
    timeout = coerce_typed(timeout, "timeout", (int, float), allow_none=True)
    request = SearchMemory(
        query=query,
        k=k,
        purpose="search",
        deadline_seconds=None if timeout is None else float(timeout),
    )
    host = host_sdk_client(process_context.current_context().require_environ())
    if host is None:
        raise RuntimeError("meiva.memory.search requires an active node host SDK socket")
    return [
        MemoryMatch(pool_root() / hit.path, hit.description, list(hit.tags), hit.score, hit.chunk)
        for hit in host.search_memory(request)
    ]


# Public binding — the plugin's wrap("memory.search", ...) replaces this name,
# leaving the private implementation (`search_unwrapped`) untouched for validation tests.
search = search_unwrapped
