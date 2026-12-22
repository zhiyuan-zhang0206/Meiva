# meiva:note
# The configured expansion list is deduplicated. Wildcards recursively discover public namespaces while excluding disabled entries and capability surfaces; explicitly naming a capability member is refused to avoid injecting whole skill bodies or tool schemas and falsely attributing them as loaded. Media filtering is per rendering call, and installed extensions are visible before rendering captures the SDK overview. The system prompt can be rebuilt when an empty context window is initialized. Delegation checks give the exact `meiva.help(meiva.skills.meiva_workflow)` invocation syntax for non-trivial work.
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.agents.prompt.capabilities import capabilities_section, capability_index_is_empty
from base.agents.to_user.models import DOCUMENT_FILENAME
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


_STEP_SKILL_INDEX = (
    "Check `# Capabilities` for relevant skills and use `meiva-workflow` to choose an approach "
    "for substantial work."
)

_STEP_RESPONSIBILITY = (
    "Is someone else already responsible? Search with `meiva.agents.list_agents(query=...)` "
    "and check existing responsibility before taking over shared work. "
    "Coordinate with the existing owner to avoid duplicate work. If you were assigned a specific "
    "task, finish it without expanding into adjacent domains."
)

_STEP_TOOLS = (
    "Check each peer's capabilities and authority, and use `meiva.agents.spawn(machine=...)` "
    "when work needs direct access to another machine's resources."
)

_STEP_PARALLEL = (
    "Proactively parallelize independent work. Do not let a separate piece of "
    "work queue behind your current one: spawn a fresh agent with a written "
    "brief when it does not. Reuse an existing idle peer when it already holds "
    "the context."
)


def delegation_check_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_delegation_check_enabled", inputs):
        return ""
    steps: list[str] = []
    if not capability_index_is_empty(inputs.live.view, inputs.live.mcp_servers):
        steps.append(_STEP_SKILL_INDEX)
    steps.append(_STEP_RESPONSIBILITY)
    steps.append(_STEP_TOOLS)
    steps.append(_STEP_PARALLEL)
    body = "\n".join(f"{n}. {step}" for n, step in enumerate(steps, start=1))
    return (
        "# Before you act — check\n\n"
        "Before taking on work, check capabilities and existing responsibilities. "
        "Respect existing authorization and budget boundaries.\n\n"
        f"{body}"
    )


def agent_workspace_pointer(slices: AgentSlices, *, agent_id: UUID | None) -> str:

    if agent_id is None or not slices.read("agent", "workspace_in_system_prompt"):
        return ""
    return (
        "# Workspace\n\n"
        "Your workspace is your per-agent folder — it is named with your agent "
        "id, and your exact path is stated in your agent-ID note. It is your "
        "own stable folder for files you download or produce (reports, "
        "statements, artifacts). It survives restarts and nothing cleans it up "
        "behind you; relative paths in file and shell operations resolve here "
        "by default. Using it is optional: work that has a natural home — a "
        "repo checkout, a location the user names — belongs there, not in the "
        "workspace. Other agents have their own; share a file by sending its "
        "absolute path."
        + workspace_section_hint(slices.history_dump)
        + f"\n\nYour workspace file `{DOCUMENT_FILENAME}` is displayed next to your messages in Meiva. "
        "Use it as an editable overview. Unread and unanswered user deliveries are stored separately and remain outstanding when this file changes. The user may return hours later "
        "and may not read every message; keep this document current, especially while "
        "waiting for a reply. File edits appear automatically; there is no publish step. "
        "Its current contents are included again after compaction. Choose the document's "
        "structure freely using Markdown. Markdown links are clickable in your conversation "
        "and this document, and linked images and videos render directly. Relative paths resolve "
        "from this document's directory. Absolute paths and ~/ paths refer to files on your machine. "
        "Keep linked files available. Follow your delivery protocol when you need a reply. "
        "Keep the panel within its soft limit "
        f"({slices.prompt.to_user_soft_limit_words} words, counted CJK-aware). "
        "Use the panel as the user's entry point and link to detailed reports or artifacts."
    )


def _long_running_operation_section(_inputs: SectionInputs) -> str:
    return (
        "# Efficient long-running operation\n\n"
        "- An agent moves between `working` and `idle`. Sidebar visibility is independent.\n"
        "- Keep working while a step is actionable. End the turn when awaiting a peer "
        "message, user decision, background command or schedule. Deliver the result and end "
        "the turn when done. Do or delegate authorized next steps this turn, and pause unfinished "
        "work only when it depends on an external result, naming the event that will wake you.\n"
        "- Run mechanical or periodic checks as a Python `script` in `meiva.schedules`. "
        "Call `meiva.agents.send_message` only when the result needs judgment or action. "
        "Run one-off long commands through `meiva.shell.run_background` or `meiva.shell.sessions`.\n"
        "- Record progress and waiting conditions in personal memory "
        "when they must survive a turn or compaction."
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
RANK_DELEGATION_CHECK = 65
RANK_LONG_RUNNING = 70
RANK_WORKSPACE = 90
RANK_CAPABILITIES = 200


FRAMEWORK_SECTIONS: tuple[FrameworkSection, ...] = (
    FrameworkSection(sdk_expand_section, RANK_SDK_EXPAND),
    FrameworkSection(_prefer_sdk_section, RANK_PREFER_SDK),
    FrameworkSection(codeact_section, RANK_CODEACT),
    FrameworkSection(ui_delivery_section, RANK_UI_DELIVERY),
    FrameworkSection(delegation_check_section, RANK_DELEGATION_CHECK),
    FrameworkSection(_long_running_operation_section, RANK_LONG_RUNNING),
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
    environ: Mapping[str, str],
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
        slices, catalog, read_live_sdk(slices.prompt, home=home, environ=environ)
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
