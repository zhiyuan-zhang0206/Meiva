from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from langchain_core.messages import HumanMessage

from agent.messages import NoteTag, system_note_message
from base.agents.context import MeivaContext
from base.agents.incarnation.host_sdk import HostSDKError, host_sdk_client
from base.log import logger
from base.paths import workspace_path

from .inherited_blocks import (
    Ancestor,
    EntryBlocks,
    SizeCaps,
    extract_inherit_body,
    render_inherited,
    split_ancestors,
)

INHERIT_FILE = "INHERIT.md"
_PER_AGENT_MEMORY_DIRNAME = "memory"


# meiva:note
# The birth chain above this agent, read from the host that runs it. A process the host did not
# launch has no chain to read, and a host that cannot answer now skips the note for this window
# (the chain is immutable, so the next establishment reads the same one).
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
def _ancestor_chain(agent_id: int, ctx: MeivaContext) -> tuple[Ancestor, ...] | None:
    host = host_sdk_client(ctx.require_environ())
    if host is None:
        logger.debug("[inherited-memory] no host SDK connection (agent {})", agent_id)
        return None
    try:
        rows = host.born_chain()
    except HostSDKError as exc:
        logger.warning(
            "[inherited-memory] born-chain read failed (agent {}): {}",
            agent_id,
            exc,
            agent_id=agent_id,
        )
        return None
    return tuple(
        Ancestor(agent_id=row.agent_id, label=row.label, machine=row.machine) for row in rows
    )


# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
def _read_entries(
    ancestors: tuple[Ancestor, ...], workspaces: Mapping[int, Path]
) -> list[EntryBlocks]:
    entries: list[EntryBlocks] = []
    for ancestor in ancestors:
        workspace = workspaces.get(ancestor.agent_id)
        if workspace is None:
            continue
        entry = workspace / _PER_AGENT_MEMORY_DIRNAME / INHERIT_FILE
        if not entry.is_file():
            continue
        try:
            text = entry.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("[inherited-memory] unreadable entry {}: {}", entry, exc)
            continue
        body = extract_inherit_body(text)
        if not body:
            continue
        entries.append(
            EntryBlocks(
                ancestor=ancestor,
                entry_path=str(entry),
                blocks=(body,),
            )
        )
    return entries


# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
def inherited_memory_note(ctx: MeivaContext) -> HumanMessage | None:
    slices = ctx.require_agent()
    depth = slices.memory.memory_inherit_depth
    if depth <= 0:
        logger.debug("[inherited-memory] disabled by settings (depth={})", depth)
        return None
    from base.cluster.machine import MachineNameMissing
    from meiva.sdk_surface.agent_identity import agent_id

    aid = agent_id(ctx)
    if ctx.hosted_context is not None:
        this_machine = ctx.hosted_context.local_machine
        rows = ctx.hosted_context.ancestors()
        chain = tuple(
            Ancestor(agent_id=row.agent_id, label=row.label, machine=row.machine) for row, _ in rows
        )
        workspaces = {row.agent_id: path for row, path in rows if path is not None}
    else:
        if aid is None or (chain := _ancestor_chain(aid, ctx)) is None:
            return None
        home = ctx.require_meiva_home()
        workspaces = {row.agent_id: workspace_path(home, row.agent_id) for row in chain}
        try:
            this_machine = ctx.require_machine().name()
        except MachineNameMissing:
            logger.warning(
                "[inherited-memory] this host has no machine name — inheritance skipped",
                agent_id=aid,
            )
            return None
    split = split_ancestors(chain, depth=depth, this_machine=this_machine)
    rendered = render_inherited(
        _read_entries(split.local, workspaces),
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
        logger.warning("[inherited-memory] {}", warning, agent_id=aid)

    content = rendered.text
    logger.info(
        "[inherited-memory] agent={} depth={} blocks={} sections={} remote={} chars={}",
        aid,
        depth,
        rendered.block_count,
        rendered.section_count,
        len(split.remote),
        len(content),
    )
    now = ctx.require_clock().now()
    return system_note_message(
        content=content,
        tag=NoteTag.INHERITED_MEMORY,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )
