# meiva:note
# The standing context of one context window: everything an Agent is told before its first input and
# again after each compaction. MMH builds it for every harness it drives, so its content does not
# depend on which harness runs the Agent or on whether Meiva Harness is installed.
# meiva:link docs/decisions/agents/context/recall/2026-12-22-mmh-owns-standing-context-and-recall.md
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from functools import partial
from zoneinfo import ZoneInfo

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.note_text import (
    RuntimeSelection,
    Workspace,
    agent_id_text,
    timezone_text,
)
from base.agents.prompt.profile import INPUT_PROFILES, display_path
from base.agents.to_user.limits import to_user_limits_from_agent
from base.api_contracts.agent_contract import Harness
from base.host.env.agent_slices import AgentSlices
from base.lm.system_note import context_window_note
from meiva.support.notes.external_notes import project_skills_text
from meiva.support.to_user.document import read_document

from ..host_local import HarnessTurn
from ..hosted_memory import AncestorChain
from ..provider.prompt_settings import AgentProfile
from .guidelines import startup_guidelines
from .memory_notes import (
    inherited_text,
    personal_index_text,
    shared_index_text,
    unreadable_inherited_text,
)
from .skills import indexed_skills, preloaded_skills_text

_SHARING_FILES = (
    "To share an existing file in your Chat reply, use a Markdown link such as "
    "[Report](./report.md) or an image such as ![Plot](./plot.png). Use a path relative to your "
    "workspace for a file inside it, and a path that starts with ~/ or an absolute path for a file "
    "outside it."
)

_AFTER_COMPACTION = (
    "The harness compacted its context. The following is your standing MMH context "
    "for the new window. Continue your current work."
)


async def window_note(
    turn: HarnessTurn,
    config: AgentProfile,
    revision: int,
    *,
    node: str,
    now: datetime,
    inputs: TimestampPolicy,
) -> str:
    """The standing context as one note; `revision` counts the compactions before this window."""
    chain = (
        AncestorChain() if turn.hosted_context is None else await turn.hosted_context.ancestors()
    )
    agent = partial(_agent_text, turn, config, node)
    zone = timezone_text(inputs.timezone, now.astimezone(ZoneInfo(inputs.timezone)))
    sections = await asyncio.to_thread(_sections, turn, config, chain, agent, zone)
    lead = (_AFTER_COMPACTION,) if revision else ()
    unreadable = unreadable_inherited_text(chain) if turn.hosted_context is not None else None
    banner = () if unreadable is None else (f"# Inherited memory unavailable\n\n{unreadable}",)
    return context_window_note("\n\n".join((*lead, *banner, *sections)))


def _sections(
    turn: HarnessTurn,
    config: AgentProfile,
    chain: AncestorChain,
    agent_text: Callable[[], str],
    zone: str,
) -> list[str]:
    """The sections of the standing context, in reading order."""
    slices = config.settings.slices
    memory = turn.hosted_context
    shown = partial(display_path, home=config.user_home, harness=config.harness)
    # Meiva Harness lists these skills in its own capability index already.
    indexed = (
        indexed_skills(slices.prompt, config.meiva_home, show=shown)
        if config.harness is Harness.MEIVA
        else frozenset[str]()
    )
    sections: tuple[tuple[str, str | None], ...] = (
        ("Sharing files", _SHARING_FILES),
        ("Timezone", zone),
        (
            "Shared memory",
            None if memory is None else shared_index_text(memory, slices, shown=shown),
        ),
        ("Agent identity", agent_text()),
        (
            "Personal memory",
            None if memory is None else personal_index_text(config.workspace, slices, shown=shown),
        ),
        (
            "Inherited memory",
            None if memory is None else inherited_text(chain.layers, slices, shown=shown),
        ),
        (
            "Preloaded skills",
            preloaded_skills_text(
                slices.prompt,
                config.meiva_home,
                show=shown,
                file_tool=INPUT_PROFILES[config.harness].file_tool,
            ),
        ),
        (
            "Project skills",
            project_skills_text(config.workspace, config.harness, show=shown, indexed=indexed),
        ),
    )
    return [
        startup_guidelines(slices, harness=config.harness, model=config.model),
        *(f"# {title}\n\n{text}" for title, text in sections if text),
    ]


def _agent_text(
    turn: HarnessTurn,
    config: AgentProfile,
    node: str,
) -> str:
    label, alias = (None, None) if turn.sender_lookup is None else turn.sender_lookup(turn.agent)
    return agent_id_text(
        turn.agent,
        alias=alias,
        label=label or config.label,
        machine=node,
        workspace=_workspace(config, config.settings.slices),
        runtime=RuntimeSelection(
            config.harness.value, config.model or "provider default", config.reasoning_effort
        ),
    )


def _workspace(config: AgentProfile, slices: AgentSlices) -> Workspace:
    display = display_path(config.workspace, home=config.user_home, harness=config.harness)
    if not slices.read("agent", "workspace_in_system_prompt"):
        return Workspace(display, None, None)
    try:
        document = read_document(config.workspace, limits=to_user_limits_from_agent(slices))
    except (OSError, ValueError) as exc:
        return Workspace(display, None, str(exc))
    return Workspace(display, document.content, None)
