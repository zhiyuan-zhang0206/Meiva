# meiva:link meiva_builtins/plugins/meiva_memory/docs/memory-index-notes.md

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from base.api_contracts.agent_contract import Harness
from base.lm.harness.handoff import (
    ContextRefresh,
    EntryPoint,
    Handoff,
    HandoffSection,
    HarnessContribution,
    RefreshContext,
)
from base.paths import memory_dir

from ..inheritance.workspace import read_workspace_inherit
from .indexes import personal_memory_dir, read_personal_memory_index, read_shared_memory_index


@dataclass(frozen=True, slots=True)
class _MemoryIndex:
    key: str
    title: str
    path: Path
    text: str


def _memory_indexes(home: Path, workspace: Path, *, agent_id: int) -> tuple[_MemoryIndex, ...]:
    shared = memory_dir(home=home)
    personal = personal_memory_dir(workspace)
    indexes: list[_MemoryIndex] = []
    shared_text = read_shared_memory_index(shared)
    if shared_text is not None:
        indexes.append(
            _MemoryIndex(
                "meiva_memory.shared", "Shared Memory Index", shared / "MEMORY.md", shared_text
            )
        )
    personal_index = read_personal_memory_index(personal, agent_id=agent_id)
    indexes.append(
        _MemoryIndex(
            "meiva_memory.personal",
            "Personal Memory Index",
            personal / "MEMORY.md",
            f"{personal_index.body}{personal_index.maintenance_suffix}",
        )
    )
    inherit_body = read_workspace_inherit(personal, agent_id=agent_id)
    if inherit_body is not None:
        indexes.append(
            _MemoryIndex(
                "meiva_memory.inherit", "Inherited Memory", personal / "INHERIT.md", inherit_body
            )
        )
    return tuple(indexes)


def _memory_handoff_section(handoff: Handoff) -> HandoffSection:
    shared = memory_dir(home=handoff.home)
    personal = personal_memory_dir(handoff.workspace)
    indexes = _memory_indexes(handoff.home, handoff.workspace, agent_id=handoff.agent_id)
    return HandoffSection(
        "Meiva Memory",
        (
            "Meiva keeps two memory stores, shared memory and personal memory. Both are plain "
            "folders of Markdown notes that you read and write with your CLI's own file tools; "
            "`meiva.help(meiva.memory)` describes the note format.",
            "",
            "**Shared memory** is read by every agent in the cluster.",
            f"- Folder: `{shared}` (`meiva.memory.SHARED_PATH`). Its index is "
            f"`{shared}/MEMORY.md`: a Setup section of facts every agent needs, then one pointer "
            "line per note.",
            "- Write here a reusable rule (with its Why and How to apply), a fact many agents "
            "repeatedly reach for, or a user ruling. Leave events and your working details out.",
            "- `meiva.memory.search` finds notes semantically.",
            "",
            "**Personal memory** is yours alone.",
            f"- Folder: `{personal}`, inside your workspace (`meiva.memory.PERSONAL_PATH`). Only "
            "you maintain it and no other agent reads it.",
            f"- Index: `{personal}/MEMORY.md`, one line per note as "
            "`- [Title](<slug>.md) - description`; the notes are `<slug>.md` beside it.",
            "- It outlives compactions and sessions: keep your durable state here, such as how "
            "you work with the user, your role boundaries and the working state you need after a "
            "compaction.",
            f"- `{personal}/INHERIT.md` (and optional `{personal}/inherit/<slug>.md`) holds "
            "domain context and execution rules for the agents you spawn; they receive it at "
            "startup.",
            *(
                line
                for index in indexes
                for line in ("", f"### {index.title} (`{index.path}`)", index.text)
            ),
        ),
    )


def _memory_refreshes(context: RefreshContext) -> tuple[ContextRefresh, ...]:
    return tuple(
        ContextRefresh(
            key=index.key,
            body=f"[Meiva notice] {index.title} (`{index.path}`):\n\n{index.text}",
            notice=f"[Meiva notice] Memory index updated: re-read `{index.path}`.",
        )
        for index in _memory_indexes(context.home, context.workspace, agent_id=context.agent_id)
    )


MEMORY_HANDOFF = HarnessContribution(
    harnesses=frozenset({Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY}),
    entries=(
        EntryPoint(
            "meiva.memory",
            "the memory note format (`meiva.help(meiva.memory)`) and `search` over shared "
            "memory; both memory folders are listed under Meiva Memory below",
        ),
    ),
    overlaps=(
        "Record what must outlive this session in Meiva Memory (shared memory and personal "
        "memory, below) in preference to your CLI's own memory or notes-file feature. Shared "
        "memory is read by every agent in the cluster and kept in order by Meiva; personal "
        "memory is yours alone and survives compactions and sessions. A CLI's own memory is "
        "local to that install, and no peer or later agent reads it.",
    ),
    sections=(_memory_handoff_section,),
    refreshes=(_memory_refreshes,),
)
