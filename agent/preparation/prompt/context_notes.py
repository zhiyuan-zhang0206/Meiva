# meiva:note
# Framework and plugin notes are stably sorted by cache rank, placing stable settings before changing memory indexes. Agent identity and concrete workspace paths live in `on_fork` notes, not the shared system prompt; a fork keeps the inherited copy byte-identical (the prefix cache it rides) and appends its own after the marker, which says the notes above are the source's. The timezone IANA name remains authoritative when an offset becomes stale across DST. Fork skill additions append at the tail to preserve the inherited prefix.
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from langchain_core.messages import HumanMessage

from agent.messages import NoteTag, system_note_message
from base.agents.context import MeivaContext
from base.agents.messages.delivery.retry_io import retryable_database_error
from base.agents.messages.reply_intent import delivery_disabled_entries
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.to_user import (
    ONGOING_FILENAME,
    ToUserLimits,
    read_document,
    read_ongoing,
    to_user_limits_from_agent,
)
from base.api_contracts.agent_contract import Harness
from base.log import logger
from base.packages.plugins.extensions import ContextNote, ExtensionRegistry
from base.packages.skills.tree import Skill, identifier, target

from .live import (
    effective_sdk_disable,
    read_plugin_expansions,
    read_skills,
    read_view,
    skipped_expand_entries,
    warn_unresolved,
)
from .note_text import (
    RuntimeSelection,
    Workspace,
    agent_id_text,
    exec_timeout_text,
    label_from_row,
    machine_name_text,
    timezone_text,
    workspace_display,
)
from .sdk_scope import ExpandSkip, SkippedExpand
from .skill_selection import SkillView, resolve_prompt_skills

# meiva:note
# Adding a framework note means answering two questions: does it show a timestamp in the timeline
# (`_NO_TIMESTAMP_NOTE_TAGS` in `base/agents/history/timeline.py`), and which rank slot it takes
# (here). Both are asserted as closed sets, so a new tag fails CI until it answers them — that is
# what keeps a note from silently inheriting a default nobody can explain later.
RANK_EXEC_TIMEOUT = 10
RANK_TIMEZONE = 15
RANK_SDK_EXPAND = 16
RANK_CLUSTER_MEMORY = 20
RANK_AGENT_ID = 30
RANK_PER_AGENT_MEMORY = 40
RANK_INHERITED_MEMORY = 45
RANK_PRELOADED_SKILLS = 50


def _ordered(extensions: ExtensionRegistry, *, fork_only: bool) -> list[ContextNote]:

    plugin_notes = [note for _plugin, note in extensions.context_notes()]
    return [n for n in (*FRAMEWORK_NOTES, *plugin_notes) if n.on_fork or not fork_only]


def context_notes(extensions: ExtensionRegistry, ctx: MeivaContext) -> list[HumanMessage]:

    return _rendered(_ordered(extensions, fork_only=False), ctx)


def fork_notes(extensions: ExtensionRegistry, ctx: MeivaContext) -> list[HumanMessage]:

    return _rendered(_ordered(extensions, fork_only=True), ctx)


def _rendered(entries: list[ContextNote], ctx: MeivaContext) -> list[HumanMessage]:
    built: list[tuple[int, HumanMessage]] = []
    for entry in entries:
        note = entry.build(ctx)
        if note is None:
            continue
        if not isinstance(note, HumanMessage):
            raise TypeError(
                f"context note {entry.build.__name__} returned {type(note).__name__}, "
                "not HumanMessage | None"
            )
        built.append((entry.rank, note))
    return [note for _, note in sorted(built, key=lambda pair: pair[0])]


def _established_agent_id(ctx: MeivaContext, note: str) -> int | None:

    from meiva.sdk_surface.agent_identity import agent_id

    aid = agent_id(ctx)
    if aid is None:
        logger.debug("[context-notes] {} note skipped: no agent identity established", note)
    return aid


def exec_timeout_note(ctx: MeivaContext) -> HumanMessage | None:

    if ctx.harness is not Harness.MEIVA:
        return None
    if _established_agent_id(ctx, "exec-timeout") is None:
        return None
    now = ctx.require_clock().now()
    return system_note_message(
        content=exec_timeout_text(ctx.require_agent().sandbox.exec_timeout_seconds),
        tag=NoteTag.EXEC_TIMEOUT,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )


def timezone_note(ctx: MeivaContext) -> HumanMessage | None:

    if _established_agent_id(ctx, "timezone") is None:
        return None
    inputs = ctx.timestamp_policy()
    now = inputs.require_now()
    return system_note_message(
        content=timezone_text(inputs.timezone, now.astimezone(ZoneInfo(inputs.timezone))),
        tag=NoteTag.TIMEZONE,
        picked_up_at=now,
        created_at=now,
        inputs=inputs,
    )


# meiva:note
# What the agent reads when its own expand configuration named entries this window's SDK reference
# could not carry: the entries by name and why, then the two ways out (open it now, or fix the
# entry). A generic "some entries were skipped" would leave the agent unable to correct anything,
# which is the gap these clauses close. The clauses are here rather than in `note_text.py` for the same
# reason the skill framings are: the note composes them with facts it already holds.
_SDK_EXPAND_SKIP_CLAUSE = {
    ExpandSkip.MISSING_MEMBER: "no member of that namespace has this name (a typo?)",
    ExpandSkip.NOT_A_TARGET: "not a member meiva.help documents (a live object or a plain value)",
}

_SDK_EXPAND_FRAMING = (
    "Your SDK reference above is missing {count} {noun} your configuration asked to expand:\n\n"
    "{listed}\n\n"
    "The rest of the reference is complete. Call meiva.help(...) on what you wanted in this turn, "
    "or correct the sdk_expand_in_system_prompt entry (the agent setting behind MEIVA_SDK_EXPAND) "
    "so the next window carries it."
)


def sdk_expand_skipped_text(entries: Sequence[SkippedExpand]) -> str:
    listed = "\n".join(
        f"- meiva.{entry.path}: {_SDK_EXPAND_SKIP_CLAUSE[entry.kind]}" for entry in entries
    )
    noun = "entry" if len(entries) == 1 else "entries"
    return _SDK_EXPAND_FRAMING.format(count=len(entries), noun=noun, listed=listed)


# meiva:note
# The note itself: it rides the head like every framework note, so a second turn does not repeat it,
# and a compaction establishes a new window and states it again — that window's problem, not noise.
def sdk_expand_note(ctx: MeivaContext) -> HumanMessage | None:
    slices = ctx.require_agent()
    skipped = skipped_expand_entries(
        slices.read("agent", "sdk_expand_in_system_prompt"),
        disabled=effective_sdk_disable(
            (
                *slices.prompt.sdk_disable,
                *delivery_disabled_entries(slices.prompt.user_delivery_mode),
            )
        ),
        plugin_expansions=read_plugin_expansions(),
    )
    if not skipped:
        return None
    now = ctx.require_clock().now()
    return system_note_message(
        content=sdk_expand_skipped_text(skipped),
        tag=NoteTag.SDK_EXPAND,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )


_LABEL_QUERY_ATTEMPTS = 3


def own_label(ctx: MeivaContext, agent_id: int) -> str | None:
    if ctx.native_owner_prompt is not None:
        if ctx.require_identity().agent_id != agent_id:
            raise ValueError("Native owner label belongs to a different agent")
        return ctx.native_owner_prompt.label

    for attempt in range(1, _LABEL_QUERY_ATTEMPTS + 1):
        try:
            with ctx.sql.cursor() as cur:
                cur.execute("SELECT label FROM agents WHERE id=%s", (agent_id,))
                return label_from_row(cur.fetchone())
        except Exception as exc:
            if attempt >= _LABEL_QUERY_ATTEMPTS or not retryable_database_error(exc):
                raise
            ctx.sql.close()
    raise AssertionError("unreachable")


def machine_clause(ctx: MeivaContext) -> str | None:

    from base.cluster.machine import MachineNameMissing

    if ctx.machine is None:
        return None
    try:
        name = ctx.machine.name()
    except MachineNameMissing:
        return None
    return machine_name_text(name)


def ongoing_context(ctx: MeivaContext, agent_id: int) -> str:
    slices = ctx.require_agent()
    if not slices.read("agent", "workspace_in_system_prompt"):
        return ""
    workspace = ctx.agent_workspace(agent_id)
    try:
        ongoing = read_ongoing(workspace, limits=to_user_limits_from_agent(slices)).content
    except (OSError, ValueError) as exc:
        logger.warning("Could not read ongoing work in {}: {}", workspace, exc)
        return ""
    if ongoing is None:
        return ""
    raw = ongoing.encode("utf-8")
    budget = slices.read("agent", "ongoing_context_max_bytes")
    excerpt = raw[:budget].decode("utf-8", errors="ignore")
    notice = (
        f"\n\nOngoing work excerpt truncated. Read `{workspace / ONGOING_FILENAME}` for the full file."
        if len(raw) > budget
        else ""
    )
    return f"Current ongoing work from `{ONGOING_FILENAME}`:\n{excerpt}{notice}"


def workspace_facts(
    workspace: Path, home: Path, *, limits: ToUserLimits, ongoing: str = ""
) -> Workspace:
    display = workspace_display(workspace, home)
    try:
        document = read_document(workspace, limits=limits)
    except (OSError, ValueError) as exc:
        return Workspace(display, None, str(exc), ongoing)
    return Workspace(display, document.content, None, ongoing)


def agent_id_note(ctx: MeivaContext) -> HumanMessage | None:

    aid = _established_agent_id(ctx, "agent-id")
    if aid is None:
        return None
    label = own_label(ctx, aid)
    machine = machine_clause(ctx)
    workspace = (
        workspace_facts(
            ctx.agent_workspace(aid),
            ctx.require_user_home(),
            limits=to_user_limits_from_agent(ctx.require_agent()),
            ongoing=ongoing_context(ctx, aid),
        )
        if ctx.require_agent().read("agent", "workspace_in_system_prompt")
        else None
    )
    from base.lm.registry import resolve_setting

    slices = ctx.require_agent()
    catalog = ctx.catalog
    effort = (
        resolve_setting(
            "reasoning_effort",
            model=slices.brain.llm_model,
            models=catalog.models,
            explicit=slices.overrides.reasoning_effort,
        )
        if catalog is not None
        else slices.overrides.reasoning_effort
    )
    now = ctx.require_clock().now()
    return system_note_message(
        content=agent_id_text(
            aid,
            label=label,
            machine=machine,
            workspace=workspace,
            runtime=RuntimeSelection(ctx.harness.value, slices.brain.llm_model, effort or None),
        ),
        tag=NoteTag.AGENT_ID,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )


_PRELOADED_SKILLS_FRAMING = (
    "Preloaded skills — each section below contains a skill's complete SKILL.md. "
    "Follow these instructions as standing guidance; you do not need to reload "
    "these bodies. Read any supporting files referenced by a skill with "
    "meiva.files.read."
)

_FORK_TAIL_SKILLS_FRAMING = (
    "Additional skills for you — each section below contains a skill's complete "
    "SKILL.md. Follow these instructions as standing guidance alongside the "
    "skills already in your context; you do not need to reload these bodies."
)


def _render_skill_bodies(
    skills: Sequence[Skill], *, label: str
) -> tuple[list[str], list[str]] | None:

    sections: list[str] = []
    injected: list[str] = []
    for skill in skills:
        skill_md = Path(skill["path"]) / "SKILL.md"
        try:
            body = skill_md.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning(
                "[{}] skill {} SKILL.md unreadable ({}), skipping",
                label,
                skill["name"],
                exc,
            )
            continue
        sections.append(f"## meiva.skills.{target(skill)}\n\n{body}")
        injected.append(identifier(skill))
    if not sections:
        return None
    logger.info("[{}] injecting {} skill(s): {}", label, len(injected), ", ".join(injected))
    return sections, injected


def _skill_bodies_note(
    skills: Sequence[Skill],
    *,
    inputs: TimestampPolicy,
    framing: str,
    label: str,
    created_at: datetime,
) -> HumanMessage | None:
    rendered = _render_skill_bodies(skills, label=label)
    if rendered is None:
        return None
    sections, _injected = rendered
    return system_note_message(
        content=framing + "\n\n" + "\n\n---\n\n".join(sections),
        tag=NoteTag.PRELOADED_SKILLS,
        picked_up_at=created_at,
        created_at=created_at,
        inputs=inputs,
    )


def preloaded_note(
    skills: Sequence[Skill],
    *,
    inputs: TimestampPolicy,
    harness: Harness,
    created_at: datetime,
) -> HumanMessage | None:

    framing = _PRELOADED_SKILLS_FRAMING
    if harness is not Harness.MEIVA:
        framing = framing.replace(
            "meiva.files.read.",
            "your native file-reading tool.",
        )
    return _skill_bodies_note(
        skills, framing=framing, label="preloaded-skills", created_at=created_at, inputs=inputs
    )


def preloaded_skills_note(ctx: MeivaContext) -> HumanMessage | None:

    prompt = ctx.require_agent().prompt
    view = read_view(
        (),
        prompt.skills_to_expand_at_start,
        (*prompt.sdk_disable, *delivery_disabled_entries(prompt.user_delivery_mode)),
        home=ctx.require_meiva_home(),
        environ=ctx.require_environ(),
    )
    selection = resolve_prompt_skills(view.expand, view)
    warn_unresolved("skills_to_expand_at_start", selection.unresolved)
    if not selection.skills:
        return None
    return preloaded_note(
        selection.skills,
        harness=ctx.harness,
        created_at=ctx.require_clock().now(),
        inputs=ctx.timestamp_policy(),
    )


def fork_tail_skills_note(
    names: list[str],
    sdk_disable: Sequence[str],
    *,
    inputs: TimestampPolicy,
    home: Path,
    environ: Mapping[str, str],
    created_at: datetime,
) -> HumanMessage | None:

    if not names:
        return None
    disabled = effective_sdk_disable(sdk_disable)
    selection = resolve_prompt_skills(
        names, SkillView((), (), disabled, read_skills(disabled, home=home, environ=environ))
    )
    warn_unresolved("fork_tail_skills", selection.unresolved)
    return _skill_bodies_note(
        selection.skills,
        framing=_FORK_TAIL_SKILLS_FRAMING,
        label="fork-tail-skills",
        created_at=created_at,
        inputs=inputs,
    )


FRAMEWORK_NOTES: tuple[ContextNote, ...] = (
    ContextNote(build=exec_timeout_note, rank=RANK_EXEC_TIMEOUT),
    ContextNote(build=timezone_note, rank=RANK_TIMEZONE),
    ContextNote(build=sdk_expand_note, on_fork=True, rank=RANK_SDK_EXPAND),
    ContextNote(build=agent_id_note, on_fork=True, rank=RANK_AGENT_ID),
    ContextNote(build=preloaded_skills_note, on_fork=True, rank=RANK_PRELOADED_SKILLS),
)
