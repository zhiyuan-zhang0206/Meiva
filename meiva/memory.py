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
from base.api_contracts.host.capabilities.host_capability_wire import SearchMemory
from base.host.env.agent_env import MEIVA_HOME_ENV
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.validation import coerce_str, coerce_typed
from meiva.sdk_surface.introspection.render.const import const
from meiva.sdk_surface.operations.attachments import attachment_transport
from meiva.support.host_sdk import host_sdk_client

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
    `meiva_harness/agent/process_boot.py`) creates a real attribute that shadows this hook.
    """
    if name == "SHARED_PATH":
        return _documented_pool(_shared_root())
    if name == "PERSONAL_PATH":
        return const(_personal_root(), doc=_PERSONAL_PATH_DOC)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# meiva:note
# The shared pool: the bound context's (its hosted pool, else its home's), else the pool of the home
# the launching host named in `MEIVA_HOME` — the case of a bare process a host started, such as an
# external harness's CodeAct subprocess, which binds no context. A process that is neither bound
# nor host-launched has no pool; the refusal is an `AttributeError`, as the module hook's must be.
def _shared_root() -> Path:
    ctx = process_context.ambient_context()
    if ctx is not None:
        return base.paths.memory_dir(home=ctx.require_meiva_home())
    environ = attachment_transport.host_process_environ()
    home = Path(environ.get(MEIVA_HOME_ENV, ""))
    if host_sdk_client(environ) is None or not home.is_absolute():
        raise AttributeError(
            "meiva.memory.SHARED_PATH needs a bound context or a host-launched process"
        )
    return base.paths.memory_dir(home=home)


# meiva:note
# The personal folder: the workspace of the agent the host SDK socket identifies when this process
# holds one (bound or bare, as `meiva.self.AGENT_ID` reads it), else that of the bound context's
# agent.
def _personal_root() -> Path:
    host = host_sdk_client(attachment_transport.host_process_environ())
    if host is not None:
        return host.identity().workspace / "memory"

    from meiva.sdk_surface.context.process.agent_identity import agent_id

    ctx = process_context.ambient_context()
    owner = None if ctx is None else agent_id(ctx)
    if ctx is None or owner is None:
        raise AttributeError("meiva.memory.PERSONAL_PATH needs an established agent identity")
    return ctx.agent_workspace() / "memory"


def pool_root() -> Path:
    """The pool root as `SHARED_PATH` reads: an assigned value wins, else the home's."""
    return globals().get("SHARED_PATH") or __getattr__("SHARED_PATH")


class MemoryMatch(NamedTuple):
    """One search result: a note and the passage of it that matched.

    path: absolute path of the note.
    description: the note's description; empty when it has none.
    tags: the note's tags, including its `type/<x>` tag.
    score: how relevant the passage is, higher first (Stage-2 `gemini-decision-2`
        relevance probability in `[0, 1]`).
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
    host = attachment_transport.require_host_client("meiva.memory.search")
    return [
        MemoryMatch(pool_root() / hit.path, hit.description, list(hit.tags), hit.score, hit.chunk)
        for hit in host.search_memory(request)
    ]


# Public binding — the plugin's wrap("memory.search", ...) replaces this name,
# leaving the private implementation (`search_unwrapped`) untouched for validation tests.
search = search_unwrapped
