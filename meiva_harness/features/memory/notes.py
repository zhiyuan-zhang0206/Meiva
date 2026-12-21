from __future__ import annotations

from pathlib import Path

from langchain_core.messages import HumanMessage

from base.log import logger
from base.paths import memory_dir
from meiva.support.context import MeivaContext
from meiva_builtins.features.memory.preparation.indexes import (
    MEMORY_INDEX_FILE,
    personal_memory_dir,
    read_personal_memory_index,
    read_shared_memory_index,
)
from meiva_harness.agent.messages import NoteTag, harness_note_message


# meiva:note
# Use absolute paths because Meiva Harness and external harnesses can have different working directories.
# meiva:link meiva_builtins/features/memory/docs/memory-index-notes.md
def shared_index_framing(shared: Path) -> str:
    return (
        f"Shared memory index (MEMORY.md) in {shared} (meiva.memory.SHARED_PATH). "
        "Use meiva.memory.search for semantic lookup."
    )


# meiva:link meiva_builtins/features/memory/docs/memory-index-notes.md
def memory_index_note(ctx: MeivaContext) -> HumanMessage | None:
    slices = ctx.require_agent()
    if not slices.read("agent", "memory_index_inject_enabled"):
        return None
    shared = (
        memory_dir(home=ctx.require_meiva_home())
        if ctx.hosted_context is None
        else ctx.hosted_context.shared_memory
    )
    text = read_shared_memory_index(shared)
    if text is None:
        return None
    now = ctx.require_clock().now()
    return harness_note_message(
        content=f"{shared_index_framing(shared)}\n\n{text}",
        tag=NoteTag.MEMORY,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )


# meiva:link meiva_builtins/features/memory/docs/memory-index-notes.md
def personal_index_framing(personal: Path) -> str:
    return (
        f"Personal memory index (MEMORY.md) in {personal} (meiva.memory.PERSONAL_PATH). "
        f"Inheritance file: `{personal}/INHERIT.md`."
    )


# meiva:link meiva_builtins/features/memory/docs/memory-index-notes.md
def per_agent_memory_note(ctx: MeivaContext) -> HumanMessage | None:
    if not ctx.require_agent().read("agent", "memory_per_agent_inject_enabled"):
        logger.debug("[per-agent-memory] disabled by settings")
        return None
    from meiva.sdk_surface.agent_identity import agent_id

    aid = agent_id(ctx)
    if ctx.hosted_context is not None:
        ws = ctx.hosted_context.workspace
    elif aid is not None:
        ws = ctx.agent_workspace(aid)
    else:
        logger.debug("[per-agent-memory] agent id not yet established, skipping")
        return None
    mem_dir = personal_memory_dir(ws)
    index = read_personal_memory_index(
        mem_dir,
        max_lines=ctx.require_agent().read("agent", "memory_per_agent_index_max_lines"),
        agent_id=aid,
    )
    logger.info(
        "[per-agent-memory] agent={} path={} lines={} {} over_cap={}",
        aid,
        mem_dir / MEMORY_INDEX_FILE,
        index.lines,
        "injected" if index.raw_text else "empty",
        index.over_cap,
    )
    now = ctx.require_clock().now()
    return harness_note_message(
        content=f"{personal_index_framing(mem_dir)}\n\n{index.body}{index.maintenance_suffix}",
        tag=NoteTag.AGENT_MEMORY,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )
