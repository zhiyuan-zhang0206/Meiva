from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from langchain_core.messages import HumanMessage

from base.log import logger
from meiva.support.context import MeivaContext
from meiva.support.host_sdk import HostSDKError, host_sdk_client
from meiva_harness.agent.messages import NoteTag, harness_note_message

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
# The birth chain above this agent with the workspaces of the ancestors on this machine, read from
# the host that runs it. A process the host did not launch has no chain to read, and a host that
# cannot answer now skips the note for this window (the chain is immutable, so the next
# establishment reads the same one).
# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
def _read_chain(
    agent: UUID, ctx: MeivaContext
) -> tuple[tuple[Ancestor, ...], dict[UUID, Path]] | None:
    host = host_sdk_client(ctx.require_environ())
    if host is None:
        logger.debug("[inherited-memory] no host SDK connection (agent {})", agent)
        return None
    try:
        chain = host.born_chain()
    except HostSDKError as exc:
        logger.warning(
            "[inherited-memory] born-chain read failed (agent {}): {}",
            agent,
            exc,
            agent_id=agent,
        )
        return None
    ancestors = tuple(
        Ancestor(uuid=row.uuid, alias=row.alias, label=row.label, host=row.host)
        for row in chain.ancestors
    )
    return ancestors, {uuid: Path(path) for uuid, path in chain.workspaces.items()}


# meiva:link meiva_builtins/features/memory/docs/memory-inheritance.md
def _read_entries(
    ancestors: tuple[Ancestor, ...], workspaces: Mapping[UUID, Path]
) -> list[EntryBlocks]:
    entries: list[EntryBlocks] = []
    for ancestor in ancestors:
        workspace = workspaces.get(ancestor.uuid)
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
    from base.api_contracts.machine_identity import MachineNameMissing
    from meiva.sdk_surface.agent_identity import agent_id

    aid = agent_id(ctx)
    if ctx.hosted_context is not None:
        this_host = ctx.hosted_context.local_host
        rows = ctx.hosted_context.ancestors()
        chain = tuple(
            Ancestor(uuid=row.uuid, alias=row.alias, label=row.label, host=row.host)
            for row, _ in rows
        )
        workspaces = {row.uuid: path for row, path in rows if path is not None}
    else:
        if aid is None or (read := _read_chain(aid, ctx)) is None:
            return None
        chain, workspaces = read
        try:
            this_host = ctx.require_machine().name()
        except MachineNameMissing:
            logger.warning(
                "[inherited-memory] this host has no name — inheritance skipped",
                agent_id=aid,
            )
            return None
    split = split_ancestors(chain, depth=depth, this_host=this_host)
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
    return harness_note_message(
        content=content,
        tag=NoteTag.INHERITED_MEMORY,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )
