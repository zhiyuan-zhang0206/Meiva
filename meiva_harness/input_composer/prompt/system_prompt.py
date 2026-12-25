# meiva:note
# The configured expansion list is deduplicated. Wildcards recursively discover public namespaces while excluding disabled entries and capability surfaces; explicitly naming a capability member is refused to avoid injecting whole skill bodies or tool schemas and falsely attributing them as loaded. Media filtering is per rendering call, and installed extensions are visible before rendering captures the SDK overview. The system prompt can be rebuilt when an empty context window is initialized.
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.agents.prompt.capabilities import capabilities_section
from base.host.env.agent_slices import AgentSlices
from meiva.support.context.extensions import ExtensionRegistry, activation
from meiva_harness.lm.catalog import ModelCatalog

from ._base_prompt import (
    capture_meiva_overview as capture_meiva_overview,
)
from ._base_prompt import (
    get_meiva_overview as get_meiva_overview,
)
from ._codeact import codeact_section as codeact_section
from .history_dump_hint import workspace_section_hint
from .live import (
    SectionInputs,
    effective_sdk_expand,
    read_live_sdk,
    render_expanded_reference,
)
from .live import (
    resolved_setting as _resolved,
)


def sdk_expand_section(inputs: SectionInputs) -> str:

    wanted = effective_sdk_expand(
        inputs.slices.read("agent", "sdk_expand_in_system_prompt"),
        disabled=inputs.live.view.disabled,
    )
    if not wanted:
        return ""
    return render_expanded_reference(
        wanted,
        disabled=inputs.live.view.disabled,
        model=inputs.slices.brain.llm_model,
        catalog=inputs.catalog,
        report=True,
    )


def _prefer_sdk_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_prefer_sdk_enabled", inputs):
        return ""
    return (
        "# Prefer your SDK\n\n"
        "When an `meiva.*` tool covers an operation, use it over a plain-Python "
        "or raw-shell equivalent."
    )


def ui_delivery_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_ui_delivery_enabled", inputs):
        return ""
    return (
        "# Deliver through the UI\n\n"
        "When you have something to show the user — a report, analysis, results, "
        "a collection — present it through the UI, not by writing a Markdown "
        "file and telling the user its path: a bare path is a poor experience, "
        "it makes the user leave the chat and open their filesystem to see what "
        "you produced.\n\n"
        "Files are still the right tool for persistence and for handing work to "
        "other agents — but the user-facing presentation goes through the UI."
    )


def agent_workspace_pointer(slices: AgentSlices, *, agent_id: UUID | None) -> str:

    if agent_id is None or not slices.read("agent", "workspace_in_system_prompt"):
        return ""
    return (
        "# Workspace\n\n"
        "Relative paths in file and shell operations resolve in your workspace by default."
        + workspace_section_hint(slices.history_dump)
    )


def _long_commands_section(_inputs: SectionInputs) -> str:
    return (
        "# Long commands\n\n"
        "Run one-off long commands through `meiva.shell.run_background` or `meiva.shell.sessions`."
    )


def _capabilities_section(inputs: SectionInputs) -> str:
    return capabilities_section(inputs.live.view, inputs.live.mcp_servers)


@dataclass(frozen=True)
class FrameworkSection:
    build: Callable[[SectionInputs], str]
    rank: int


RANK_SDK_EXPAND = 10
RANK_PREFER_SDK = 15
RANK_CODEACT = 20
RANK_UI_DELIVERY = 55
RANK_LONG_COMMANDS = 70
RANK_WORKSPACE = 90
RANK_CAPABILITIES = 200


FRAMEWORK_SECTIONS: tuple[FrameworkSection, ...] = (
    FrameworkSection(sdk_expand_section, RANK_SDK_EXPAND),
    FrameworkSection(_prefer_sdk_section, RANK_PREFER_SDK),
    FrameworkSection(codeact_section, RANK_CODEACT),
    FrameworkSection(ui_delivery_section, RANK_UI_DELIVERY),
    FrameworkSection(_long_commands_section, RANK_LONG_COMMANDS),
    FrameworkSection(_capabilities_section, RANK_CAPABILITIES),
)


def _assemble_sections(
    framework_sections: tuple[FrameworkSection, ...],
    inputs: SectionInputs,
    extensions: ExtensionRegistry,
    *,
    agent_id: UUID | None,
    excluded: frozenset[str],
) -> list[str]:
    ranked: list[tuple[int, str]] = []
    for entry in framework_sections:
        text = entry.build(inputs)
        if text:
            ranked.append((entry.rank, text))
    workspace = agent_workspace_pointer(inputs.slices, agent_id=agent_id)
    if workspace:
        ranked.append((RANK_WORKSPACE, workspace))
    for plugin, section in extensions.system_prompt_sections():
        if section.build.__name__ in excluded:
            continue
        contribution = section.build(inputs.slices, catalog=inputs.catalog)
        if contribution:
            ranked.append((section.rank, contribution))
            activation.record(
                plugin,
                "systemPromptSections",
                section.build.__name__,
                model=inputs.slices.brain.llm_model,
                detail=(
                    f"chars={len(contribution)} "
                    f"sha={hashlib.sha256(contribution.encode()).hexdigest()[:12]}"
                ),
            )
    return [text for _, text in sorted(ranked, key=lambda pair: pair[0])]


def _join_prompt_parts(parts: list[str]) -> str:
    return "\n\n".join(stripped for part in parts if (stripped := part.strip()))


def build_system_prompt(
    extensions: ExtensionRegistry,
    slices: AgentSlices,
    *,
    agent_id: UUID | None,
    catalog: ModelCatalog,
    home: Path,
    user_home: Path,
    workspace: Path | None = None,
) -> str:

    from ._base_prompt import (
        BASE_SYSTEM_PROMPT,
        CODE_ACTION_PREAMBLE,
        SEQUENTIAL_TOOL_CALLS_NOTE,
        get_meiva_overview,
    )

    sequential = (
        SEQUENTIAL_TOOL_CALLS_NOTE if slices.prompt.prompt_sequential_tool_calls_enabled else ""
    )
    if slices.read("agent", "prompt_sdk_overview_enabled"):
        parts = [
            BASE_SYSTEM_PROMPT.format(
                _SEQUENTIAL_TOOL_CALLS=sequential, _MEIVA_OVERVIEW=get_meiva_overview()
            )
        ]
    else:
        parts = [CODE_ACTION_PREAMBLE.format(_SEQUENTIAL_TOOL_CALLS=sequential)]

    inputs = SectionInputs(
        slices,
        catalog,
        read_live_sdk(slices.prompt, home=home, user_home=user_home, workspace=workspace),
    )
    parts.extend(
        _assemble_sections(
            FRAMEWORK_SECTIONS,
            inputs,
            extensions,
            agent_id=agent_id,
            excluded=frozenset(),
        )
    )

    identity = catalog.identities.get(slices.brain.llm_model)
    if identity:
        parts.append(identity)

    if slices.read("agent", "prompt_knowledge_cutoff_enabled"):
        cutoff = catalog.knowledge_cutoffs.get(slices.brain.llm_model)
        if cutoff:
            parts.append(f"Knowledge cutoff: {cutoff}")

    return _join_prompt_parts(parts) + "\n"
