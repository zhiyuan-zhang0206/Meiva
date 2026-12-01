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
import meiva as _meiva
from base.agents.context.gateway_client import memory_search as _client
from base.api_contracts.agent_contract import IndexerUnavailable as IndexerUnavailable
from meiva.sdk_surface import process_context
from meiva.sdk_surface.validation import coerce_str, coerce_typed

__all_for_meiva__ = ["SHARED_PATH", "PERSONAL_PATH", "MemoryMatch", "search"]


_SHARED_PATH_DOC = """Root folder of shared notes. Its index is `MEMORY.md`.

Write a note with `meiva.files.write(meiva.memory.SHARED_PATH / "topic/name.md", text)`.
A result from `search` may refer to a note that is still syncing to this machine.
"""

_PERSONAL_PATH_DOC = """Root folder of your personal notes within your workspace.

Write a note with `meiva.files.write(meiva.memory.PERSONAL_PATH / "name.md", text)`.
Maintain `MEMORY.md` with one line per note: `- [Title](<slug>.md) - description`.
The inheritance file is `INHERIT.md` in this folder.
"""


@functools.cache
def _documented_pool(home: Path) -> Path:
    """The pool root for `home`, wrapped once so every read of one home is one object."""
    return _meiva.const(base.paths.memory_dir(home=home), doc=_SHARED_PATH_DOC)


def __getattr__(name: str) -> Path:
    """`SHARED_PATH` and `PERSONAL_PATH`, resolved when read so the module never captures the home or
    the agent identity at import.

    An assignment (`memory.SHARED_PATH = ...`, the isolated-evaluation boot in
    `agent/process_boot.py`) creates a real attribute that shadows this hook.
    """
    if name == "SHARED_PATH":
        return _documented_pool(process_context.current_context().require_meiva_home())
    if name == "PERSONAL_PATH":
        from meiva.sdk_surface.agent_identity import agent_id

        owner = agent_id()
        if owner is None:
            # An AttributeError, as for any name the module does not have: `hasattr` and the help
            # renderer ask about it before an identity exists.
            raise AttributeError("meiva.memory.PERSONAL_PATH needs an established agent identity")
        home = process_context.current_context().require_meiva_home()
        return _meiva.const(
            base.paths.workspace_dir(owner, home=home) / "memory", doc=_PERSONAL_PATH_DOC
        )
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def pool_root() -> Path:
    """The pool root as `SHARED_PATH` reads: an assigned value wins, else the home's."""
    return globals().get("SHARED_PATH") or __getattr__("SHARED_PATH")


class MemoryMatch(NamedTuple):
    """One search result: a note and the passage of it that matched.

    path: absolute path of the note.
    description: the note's description; empty when it has none.
    tags: the note's tags, including its `type/<x>` tag.
    score: probability from 0 to 1 that the passage is relevant to the query.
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
    deserves. `timeout` bounds each search attempt in seconds; omit it to use the
    configured limit."""
    query = coerce_str(query, "query")
    k = coerce_typed(k, "k", int)
    timeout = coerce_typed(timeout, "timeout", (int, float), allow_none=True)
    results = _client.memory_search(
        query, k, purpose="search", timeout=timeout, context=_meiva.context
    )
    return [
        MemoryMatch(pool_root() / r.path, r.description, list(r.tags), r.score, r.chunk)
        for r in results
    ]


# Public binding — the plugin's wrap("memory.search", ...) replaces this name,
# leaving the private implementation (`search_unwrapped`) untouched for validation tests.
search = search_unwrapped
