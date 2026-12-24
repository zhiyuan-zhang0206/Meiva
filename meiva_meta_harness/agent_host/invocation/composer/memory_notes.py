# meiva:link meiva_builtins/features/memory/docs/memory-index-notes.md
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from base.api_contracts.host.host_capability_wire import BornAncestor
from base.host.env.agent_slices import AgentSlices
from base.log import logger
from base.packages.text_budget import LengthBudget, Level, Unit, evaluate

from ..hosted_memory import HostedMemory
from .inherited_blocks import (
    Ancestor,
    EntryBlocks,
    SizeCaps,
    extract_inherit_body,
    render_inherited,
    split_ancestors,
)

_INDEX_FILE = "MEMORY.md"
_INHERIT_FILE = "INHERIT.md"
_PERSONAL_DIRNAME = "memory"

_OVER_CAP_NOTE = (
    "\n\n---\n[maintenance] This index is {lines} lines, over the "
    "{cap}-line soft cap — move detail into entry files and prune stale "
    "pointers to keep it lean."
)


def _read(path: Path) -> str:
    """The stripped text of an optional memory file, empty when it is absent or unreadable."""
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("[standing-context] unreadable memory file {}: {}", path, exc)
        return ""


def shared_index_text(
    memory: HostedMemory, slices: AgentSlices, *, shown: Callable[[Path], str]
) -> str | None:
    if not slices.read("agent", "memory_index_inject_enabled"):
        return None
    index = _read(memory.shared_memory / _INDEX_FILE)
    if not index:
        return None
    return (
        f"Shared memory index (MEMORY.md) in {shown(memory.shared_memory)} "
        f"(meiva.memory.SHARED_PATH). Use meiva.memory.search for semantic lookup.\n\n{index}"
    )


def personal_index_text(
    workspace: Path, slices: AgentSlices, *, shown: Callable[[Path], str]
) -> str | None:
    if not slices.read("agent", "memory_per_agent_inject_enabled"):
        return None
    personal = workspace / _PERSONAL_DIRNAME
    path = personal / _INDEX_FILE
    try:
        personal.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    except OSError as exc:
        logger.warning("[standing-context] unable to initialize {}: {}", path, exc)
    index = _read(path)
    cap = slices.read("agent", "memory_per_agent_index_max_lines")
    size = evaluate(index, LengthBudget(Unit.LINES, soft=max(cap, 0)))
    maintenance = (
        "" if size.level is Level.OK else _OVER_CAP_NOTE.format(lines=size.measured, cap=cap)
    )
    return (
        f"Personal memory index (MEMORY.md) in {shown(personal)} "
        f"(meiva.memory.PERSONAL_PATH). "
        f"Inheritance file: `{shown(personal / _INHERIT_FILE)}`.\n\n"
        f"{index or '(no content)'}{maintenance}"
    )


# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
def inherited_text(
    memory: HostedMemory,
    ancestors: tuple[tuple[BornAncestor, Path | None], ...],
    slices: AgentSlices,
    *,
    shown: Callable[[Path], str],
) -> str | None:
    depth = slices.memory.memory_inherit_depth
    if depth <= 0:
        return None
    split = split_ancestors(
        tuple(Ancestor(row.uuid, row.alias, row.label, row.host) for row, _ in ancestors),
        depth=depth,
        this_host=memory.local_host,
    )
    workspaces = {row.uuid: path for row, path in ancestors}
    entries: list[EntryBlocks] = []
    for ancestor in split.local:
        workspace = workspaces[ancestor.uuid]
        if workspace is None:
            continue
        path = workspace / _PERSONAL_DIRNAME / _INHERIT_FILE
        if body := extract_inherit_body(_read(path)):
            entries.append(EntryBlocks(ancestor, shown(path), (body,)))
    rendered = render_inherited(
        entries,
        split.remote,
        depth=depth,
        caps=SizeCaps(
            block_chars=slices.read("agent", "memory_inherit_max_block_chars"),
            total_chars=slices.read("agent", "memory_inherit_max_total_chars"),
        ),
    )
    if rendered is None:
        return None
    for warning in rendered.warnings:
        logger.warning("[standing-context] inherited memory: {}", warning)
    return rendered.text
