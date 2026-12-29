# meiva:link meiva_builtins/features/memory/docs/memory-index-notes.md
from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from uuid import UUID

from base.api_contracts.host.agents.ancestor_wire import AncestorLayer
from base.host.env.agent_slices import AgentSlices
from base.log import logger
from base.packages.text_budget import LengthBudget, Level, Unit, evaluate

from ..hosted_memory import AncestorChain, HostedMemory
from .inherited_blocks import (
    EntryBlocks,
    SizeCaps,
    render_inherited,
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
    layers: Sequence[AncestorLayer],
    slices: AgentSlices,
    *,
    shown: Callable[[Path], str],
) -> str | None:
    """The inherited-memory note of the readable ancestor layers, nearest first."""
    depth = slices.memory.memory_inherit_depth
    if depth <= 0:
        return None
    entries: list[EntryBlocks] = []
    for layer in layers[:depth]:
        if layer.inherit_path is None or layer.inherit_body is None:
            continue
        entries.append(EntryBlocks(layer, shown(Path(layer.inherit_path)), (layer.inherit_body,)))
    rendered = render_inherited(
        entries,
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


def _unreadable_name(ancestor: UUID, host: str | None) -> str:
    return str(ancestor) if host is None else f"{ancestor} on Host {host}"


# meiva:note
# The note a context window opens with when an ancestor's memory could not be read this time: the
# window still opens, names the ancestors that did not answer, and the Host asks again at the
# start of each turn.
def unreadable_inherited_text(chain: AncestorChain) -> str | None:
    if not chain.unreadable:
        return None
    names = "; ".join(_unreadable_name(row.uuid, row.host) for row in chain.unreadable)
    return (
        "The memory your ancestors share in `memory/INHERIT.md` was not read this time from "
        f"ancestor {names}: its Host did not answer. The Host asks again at the start of every "
        "turn and delivers that memory in a notice as soon as it can be read."
    )
