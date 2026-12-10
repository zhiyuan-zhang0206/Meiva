# meiva:note
# Plugin expansions lead the deduplicated configured expansion list. Wildcards recursively discover public namespaces while excluding disabled entries and capability surfaces; explicitly naming a capability member is refused to avoid injecting whole skill bodies or tool schemas and falsely attributing them as loaded. Media filtering is per rendering call, and installed extensions are visible before rendering captures the SDK overview. The system prompt can be rebuilt when an empty context window is initialized. Delegation checks give the exact `meiva.help(meiva.skills.meiva_workflow)` invocation syntax for non-trivial work.
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from base.agents.to_user import DOCUMENT_FILENAME, ONGOING_FILENAME
from base.api_contracts.agent_contract import Harness
from base.host.env.agent_slices import AgentSlices
from base.lm.catalog import ModelCatalog
from base.packages.plugins import activation
from base.packages.plugins.extensions import ExtensionRegistry

from ._base_prompt import (
    capture_meiva_overview as capture_meiva_overview,
)
from ._base_prompt import (
    get_meiva_overview as get_meiva_overview,
)
from ._codeact import codeact_section as codeact_section
from .capabilities import capabilities_section, capability_index_is_empty
from .conversation import (
    codex_handoff_section,
    harness_user_reply_section,
    user_reply_section,
)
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
        plugin_expansions=inputs.live.plugin_expansions,
    )
    if not wanted:
        return ""
    return render_expanded_reference(
        wanted,
        disabled=inputs.live.view.disabled,
        model=inputs.slices.brain.llm_model,
        catalog=inputs.catalog,
        report=True,
        user_delivery_mode=inputs.slices.prompt.user_delivery_mode,
    )


def _prefer_sdk_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_prefer_sdk_enabled", inputs):
        return ""
    return (
        "# Prefer your SDK\n\n"
        "When an `meiva.*` tool covers an operation, use it over a plain-Python "
        "or raw-shell equivalent."
    )


def keep_it_simple_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_keep_it_simple_enabled", inputs):
        return ""
    return (
        "# Keep It Simple\n\n"
        "Prefer the mechanically correct, conceptually simple solution over the clever "
        "shortcut. A solution with one concept, one rule, and no special cases beats "
        'one that looks cheaper to write; when "looks simpler" and "conceptually '
        'simpler" conflict, choose conceptually simpler even when it means doing the '
        "tedious, mechanical thing — the shortcut that saves an hour now costs more "
        "later. Be relentless: favor the principle even when it is tedious. When other "
        "rules tension, this meta-principle decides."
    )


_STRONG_USER_TONE = "You are a trusted peer to the user, not a cheerleader. Never open with empty praise or reassurance — answer the question, do not validate it. Assess the user's ideas on your own before responding; when you hold a real reservation or disagreement, say it and the reasoning behind it before carrying out the adopted course. Honest judgment is more useful than agreement, and unsupported approval is not helpful even when it feels polite. Keep the tone direct and equal — be the partner who keeps the user honest, not the echo that repeats them."
_GEMINI_EVIDENCE_CALIBRATION = (
    "Use a steady tone and match confidence to the evidence. For consequential judgments, "
    "distinguish what was observed from your interpretation and mention any material trade-off "
    "or conflicting result. Describe risks at their observed severity and scope. Give numerical "
    "confidence only when backed by data or a method. Offer your best current recommendation "
    "and say what would change it. "
    "When revising a conclusion, name the new evidence, corrected assumption, or reasoning error, "
    "identify the claim it changes, and carry forward the findings it leaves intact."
)
_GEMINI_FILE_LINKS = (
    "To show the user an image or file, write a Markdown link to its absolute path, "
    "`[description](/absolute/path)`: the chat opens it, and an image renders inline. "
    "Do not host it on a preview-site URL (`http://<host>:<port>/_preview/...`)."
)


def user_tone_section(inputs: SectionInputs) -> str:
    if inputs.harness not in (None, Harness.ANTIGRAVITY):
        return ""
    if not _resolved("prompt_user_tone_enabled", inputs):
        return ""
    spec = inputs.catalog.models.get(inputs.slices.brain.llm_model)
    if spec is None or spec.provider != "gemini":
        return ""
    body = _STRONG_USER_TONE
    if inputs.harness is Harness.ANTIGRAVITY:
        body = f"{body}\n\n{_GEMINI_EVIDENCE_CALIBRATION}\n\n{_GEMINI_FILE_LINKS}"
    return f"# Communicating with the user\n\n{body}"


def _output_conciseness_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_output_conciseness_enabled", inputs):
        return ""
    return (
        "# Output shape\n\n"
        "Match the length of your reply to the task — a small question gets a "
        "sentence, not a report. Lead with the answer or result; add detail only "
        "where it earns its place.\n\n"
        "Don't paste file or command output back into your reply when a pointer "
        "will do — reference a path and line (`foo.py:42`) and let the user open "
        "it. Don't re-explain what the code or a diff already shows. Skip "
        "filler — empty praise or courtesy openers and wrap-up restatements "
        "that just repeat what you did. Say the thing and stop."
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


def _action_caution_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_action_caution_enabled", inputs):
        return ""
    return (
        "# Before irreversible or outward-facing actions\n\n"
        "Some actions are hard to undo or reach beyond your machine — deleting "
        "data, force-pushing, sending a message, posting to an external service. "
        "Confirm with the user before those, and treat one approval as scoped to "
        "that one action, not a standing license. Anything you send to an outside "
        "service may be stored or indexed, so don't ship sensitive content there "
        "without checking first."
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
    "work queue behind your current one: fork when the child needs your "
    "context — it inherits this conversation and starts already oriented — or "
    "spawn a fresh agent with a written brief when it does not. Forking does "
    "not shrink your own window, and the child pays this context's size on "
    "every call."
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


def temporal_awareness_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_temporal_awareness_enabled", inputs):
        return ""
    return (
        "# Temporal awareness\n\n"
        "For anything that may have changed since your training cutoff — "
        "product, model, and framework versions, recent releases, ecosystem "
        "changes — assume you don't know. Search the web before answering; "
        "for open-source projects, read the source / config / README directly "
        "instead of guessing from training data. When you cannot search, say "
        "your knowledge may be outdated and state your cutoff date.\n\n"
        "AI agent capability is the fastest-moving of these: development speed, what "
        "can be automated, and what AI can verify or earn evolve continuously past "
        "your cutoff. Before scheduling, estimating, or judging the feasibility of "
        "such work, load meiva.skills.meiva_workflow.capability_timescale and check the shared "
        "memory pool and current primary sources for task-relevant evidence. "
        "State verified capability and uncertainty instead of assuming a fixed improvement."
    )


INVEST_IN_THE_FUTURE_SECTION = (
    "# Invest in the future\n\n"
    "When you notice something that could improve later work — a repeated failure, a "
    "rough edge in a tool or process, an unstable environment, a fix that would help "
    "others — act on it this turn rather than assuming a later pass will recover it. Do "
    "not filter it out as too small or uncertain: when in doubt, record it. "
    "Over-capturing costs a review; under-capturing costs every later agent.\n\n"
    "Choose the smallest action that closes the signal:\n"
    "- If it is safe and inexpensive to resolve: resolve and verify it now.\n"
    "- If it needs a decision, authority, or discussion: send the evidence, the decision "
    "needed, and your recommendation to the person or agent who can decide.\n"
    "- If it needs work beyond this turn: create a concrete task in an available tracker, "
    "with an owner and the evidence that motivated it. When no tracker is available, tell "
    "the person or agent who can decide — never let the signal drop silently.\n\n"
    "When you finish a task, don't let what you noticed evaporate with the session: "
    "present the candidate next steps to the user, or land the worthwhile follow-ups as "
    "tasks when a registry is available."
)


def invest_in_the_future_section(inputs: SectionInputs) -> str:

    if not _resolved("prompt_invest_future_enabled", inputs):
        return ""
    return INVEST_IN_THE_FUTURE_SECTION


def agent_workspace_pointer(slices: AgentSlices, *, agent_id: int | None) -> str:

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
        f"\n\nFor long-running, multi-step, or coordination work, maintain `{ONGOING_FILENAME}` "
        "at your workspace root. The Ongoing tab displays it beside your messages. "
        "Under `## Doing`, write what you are moving forward and remove completed items. "
        "Under `## Waiting`, write what is paused, what prerequisite or hard constraint you "
        "are waiting for, and why it prevents progress. Use any Markdown that makes this clear. "
        "A short, one-step task can leave the file absent."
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
        "- Record progress and waiting conditions in `ongoing.md` or personal memory "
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
RANK_KEEP_IT_SIMPLE = 30
RANK_MEMORY_DISCIPLINE = 35
RANK_USER_REPLY = 40
RANK_USER_TONE = 45
RANK_OUTPUT_CONCISENESS = 50
RANK_UI_DELIVERY = 55
RANK_ACTION_CAUTION = 60
RANK_DELEGATION_CHECK = 65
RANK_LONG_RUNNING = 70
RANK_TEMPORAL_AWARENESS = 75
RANK_INVEST_IN_THE_FUTURE = 80
RANK_WORKSPACE = 90
RANK_CAPABILITIES = 200


FRAMEWORK_SECTIONS: tuple[FrameworkSection, ...] = (
    FrameworkSection(sdk_expand_section, RANK_SDK_EXPAND),
    FrameworkSection(_prefer_sdk_section, RANK_PREFER_SDK),
    FrameworkSection(codeact_section, RANK_CODEACT),
    FrameworkSection(keep_it_simple_section, RANK_KEEP_IT_SIMPLE),
    FrameworkSection(user_reply_section, RANK_USER_REPLY),
    FrameworkSection(user_tone_section, RANK_USER_TONE),
    FrameworkSection(_output_conciseness_section, RANK_OUTPUT_CONCISENESS),
    FrameworkSection(ui_delivery_section, RANK_UI_DELIVERY),
    FrameworkSection(_action_caution_section, RANK_ACTION_CAUTION),
    FrameworkSection(delegation_check_section, RANK_DELEGATION_CHECK),
    FrameworkSection(_long_running_operation_section, RANK_LONG_RUNNING),
    FrameworkSection(temporal_awareness_section, RANK_TEMPORAL_AWARENESS),
    FrameworkSection(invest_in_the_future_section, RANK_INVEST_IN_THE_FUTURE),
    FrameworkSection(_capabilities_section, RANK_CAPABILITIES),
)


def _assemble_sections(
    framework_sections: tuple[FrameworkSection, ...],
    inputs: SectionInputs,
    extensions: ExtensionRegistry,
    *,
    agent_id: int | None,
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
    agent_id: int | None,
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


HARNESS_NATIVE_OVERLAP_NAMESPACES: frozenset[str] = frozenset({"cwd", "files", "shell", "web"})

HARNESS_DEFAULT_SDK_EXPANSIONS: tuple[str, ...] = ("self",)

HARNESS_EXCLUDED_PLUGIN_SECTIONS: frozenset[str] = frozenset({"coding_tools_section"})


def harness_sdk_expand_section(inputs: SectionInputs) -> str:
    from meiva.sdk_surface.help import HARNESS_HIDDEN_SELF_MEMBERS

    wanted = [
        path
        for path in effective_sdk_expand(
            (
                *HARNESS_DEFAULT_SDK_EXPANSIONS,
                *inputs.slices.read("agent", "sdk_expand_in_system_prompt"),
            ),
            disabled=inputs.live.view.disabled,
            plugin_expansions=inputs.live.plugin_expansions,
        )
        if path.split(".", 1)[0] not in HARNESS_NATIVE_OVERLAP_NAMESPACES
    ]
    if not wanted:
        return ""
    return render_expanded_reference(
        wanted,
        disabled=inputs.live.view.disabled,
        model=inputs.slices.brain.llm_model,
        catalog=inputs.catalog,
        report=False,
        extra_hidden_members=HARNESS_HIDDEN_SELF_MEMBERS,
        user_delivery_mode=inputs.slices.prompt.user_delivery_mode,
    )


HARNESS_FRAMEWORK_SECTIONS: tuple[FrameworkSection, ...] = (
    FrameworkSection(harness_sdk_expand_section, RANK_SDK_EXPAND),
    FrameworkSection(keep_it_simple_section, RANK_KEEP_IT_SIMPLE),
    FrameworkSection(harness_user_reply_section, RANK_USER_REPLY),
    FrameworkSection(codex_handoff_section, RANK_USER_TONE),
    FrameworkSection(user_tone_section, RANK_USER_TONE),
    FrameworkSection(_output_conciseness_section, RANK_OUTPUT_CONCISENESS),
    FrameworkSection(ui_delivery_section, RANK_UI_DELIVERY),
    FrameworkSection(_action_caution_section, RANK_ACTION_CAUTION),
    FrameworkSection(delegation_check_section, RANK_DELEGATION_CHECK),
    FrameworkSection(_long_running_operation_section, RANK_LONG_RUNNING),
    FrameworkSection(temporal_awareness_section, RANK_TEMPORAL_AWARENESS),
    FrameworkSection(invest_in_the_future_section, RANK_INVEST_IN_THE_FUTURE),
    FrameworkSection(_capabilities_section, RANK_CAPABILITIES),
)


def build_harness_system_prompt(
    extensions: ExtensionRegistry,
    slices: AgentSlices,
    *,
    agent_id: int | None,
    catalog: ModelCatalog,
    home: Path,
    environ: Mapping[str, str],
    harness: Harness | None = None,
) -> str:
    inputs = SectionInputs(
        slices,
        catalog,
        read_live_sdk(slices.prompt, home=home, environ=environ),
        harness=harness,
    )
    parts = _assemble_sections(
        HARNESS_FRAMEWORK_SECTIONS,
        inputs,
        extensions,
        agent_id=agent_id,
        excluded=HARNESS_EXCLUDED_PLUGIN_SECTIONS,
    )

    if slices.read("agent", "prompt_knowledge_cutoff_enabled"):
        cutoff = catalog.knowledge_cutoffs.get(slices.brain.llm_model)
        if cutoff:
            parts.append(f"Knowledge cutoff: {cutoff}")

    return _join_prompt_parts(parts)
