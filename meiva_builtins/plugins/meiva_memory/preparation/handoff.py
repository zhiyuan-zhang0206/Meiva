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
            f"- Shared memory: `{shared}` (`meiva.memory.SHARED_PATH`), "
            f"index `{shared}/MEMORY.md`.",
            f"- Personal memory: `{personal}` (`meiva.memory.PERSONAL_PATH`), "
            f"index `{personal}/MEMORY.md`.",
            f"- Inheritance file: `{personal}/INHERIT.md`.",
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
            "semantic `search` over shared memory",
        ),
    ),
    overlaps=(
        "Use shared memory and personal memory in Meiva in preference to your CLI's own memory "
        "or notes-file feature.",
    ),
    sections=(_memory_handoff_section,),
    refreshes=(_memory_refreshes,),
)
