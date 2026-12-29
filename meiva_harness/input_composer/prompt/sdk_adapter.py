"""Read the loaded SDK and turn its visible surface into prompt data."""

from __future__ import annotations

import contextlib
import inspect
import io
import logging
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from types import ModuleType, SimpleNamespace

from base.agents.prompt.capabilities import McpServer
from base.agents.prompt.profile import display_path
from base.agents.prompt.sdk_scope import (
    CAPABILITY_SURFACES,
    ExpandSkip,
    SkippedExpand,
    disabled_by_sdk_config,
    expand_plan,
    fence_sdk_stub,
)
from base.agents.prompt.skill_selection import SkillView, resolve_prompt_skills
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.boundary.untyped import object_of
from base.host.env.agent_slices import AgentSlices, Prompt
from base.packages.skills.tree import Skill
from meiva_harness.lm.catalog import ModelCatalog

from ._inputs import LiveSdk, PromptSdk


def effective_sdk_disable(configured: Sequence[str]) -> tuple[str, ...]:
    from meiva.sdk_surface.lifecycle.members import sdk_disable

    return (*configured, *sorted(sdk_disable.applied_entries()))


def warn_unresolved(config_field: str, names: Sequence[str]) -> None:
    for name in names:
        logging.getLogger(__name__).warning(
            "%s: skill %r not found among loaded skills, skipping", config_field, name
        )


def read_skills(
    disabled: Sequence[str], *, home: Path, user_home: Path, workspace: Path | None = None
) -> tuple[Skill, ...]:
    if disabled_by_sdk_config("skills", disabled):
        return ()
    from base.packages.skills.indexing import names_under
    from meiva.sdk_surface.lifecycle import skill_sources

    return tuple(
        names_under(
            home,
            show=partial(display_path, home=user_home, harness=Harness.MEIVA),
            workspace=workspace,
            provider_roots=skill_sources.roots(),
        )
    )


def read_view(
    inject: tuple[str, ...],
    expand: tuple[str, ...],
    configured_disable: Sequence[str],
    *,
    home: Path,
    user_home: Path,
    workspace: Path | None = None,
) -> SkillView:
    disabled = effective_sdk_disable(configured_disable)
    return SkillView(
        inject,
        expand,
        disabled,
        read_skills(disabled, home=home, user_home=user_home, workspace=workspace)
        if inject or expand
        else (),
    )


def skill_view(
    prompt: Prompt, *, home: Path, user_home: Path, workspace: Path | None = None
) -> SkillView:
    view = read_view(
        prompt.skills_to_inject_into_system_prompt,
        prompt.skills_to_expand_at_start,
        prompt.sdk_disable,
        home=home,
        user_home=user_home,
        workspace=workspace,
    )
    warn_unresolved(
        "skills_to_inject_into_system_prompt", resolve_prompt_skills(view.inject, view).unresolved
    )
    return view


# meiva:note
# The `description` of the configured MCP server `server`: None when it gave none, and a `TypeError` naming
# the server when it gave a non-string (the same reading as `meiva.mcps`).
def _description(server: str, spec: Mapping[str, object]) -> str | None:
    description = spec.get("description")
    if description is None:
        return None
    if not isinstance(description, str):
        raise TypeError(f"{server}: description must be a string, got {type(description).__name__}")
    return description


def read_mcp_servers(disabled: Sequence[str], *, home: Path) -> tuple[McpServer, ...]:
    if disabled_by_sdk_config("mcps", disabled):
        return ()
    from base.host.net.mcp.config import load_mcp_config

    configured = load_mcp_config(home=home)
    return tuple(
        McpServer(name, _description(name, configured[name])) for name in sorted(configured)
    )


# meiva:note
# The docstring of `meiva.self.compact`, the SDK-owned contract a summary model that cannot call
# tools is shown. Imported on call so that building a prompt does not make the `self` namespace
# resident.
def read_compact_doc() -> str | None:
    from meiva.self import compact

    return compact.__doc__


def read_live_sdk(
    prompt: Prompt, *, home: Path, user_home: Path, workspace: Path | None = None
) -> LiveSdk:
    view = skill_view(prompt, home=home, user_home=user_home, workspace=workspace)
    return LiveSdk(view, read_mcp_servers(view.disabled, home=home))


# meiva:note
# What a configured expand path resolves to, in the two facts its callers need: the object to
# render, or the reason there is nothing to render. The renderer and the context note that names
# the path back to the agent both ask here, so the reference cannot drop an entry the note calls
# fine (or call one fine that never rendered). A first segment missing from this process is
# `UNRESOLVED` rather than a typo: the same read fails for an entry whose namespace this process
# does not serve.
def read_expand_entry(path: str) -> tuple[object | None, ExpandSkip | None]:
    import meiva
    from meiva.sdk_surface.introspection.help import is_documentable_target

    head, _, rest = path.partition(".")
    try:
        target = object_of(getattr, meiva, head)
    except AttributeError:
        return None, ExpandSkip.UNRESOLVED
    for segment in rest.split(".") if rest else ():
        try:
            target = object_of(getattr, target, segment)
        except AttributeError:
            return None, ExpandSkip.MISSING_MEMBER
    if not is_documentable_target(target):
        return None, ExpandSkip.NOT_A_TARGET
    return target, None


# meiva:note
# The concrete expansion list one section renders: `*` replaced by the
# namespaces this process serves, then the configured entries, deduplicated, minus the ones
# MEIVA_SDK_DISABLE removes. It lives here rather than in `system_prompt.py` because the list is a
# read of the live SDK, and the context note that reports a dropped entry asks the same question —
# one owner answers both, so the note cannot name an entry the reference rendered.
def effective_sdk_expand(configured: Sequence[str], *, disabled: Sequence[str]) -> list[str]:
    plan = expand_plan(
        configured,
        discovered=discover_all_namespaces(disabled) if "*" in configured else (),
    )
    for path in plan.refused:
        logging.getLogger(__name__).warning(
            "sdk_expand_in_system_prompt: refusing %r — expanding one member of a "
            "capability surface would render that skill's entry (or that "
            "server's tool schemas) into every prompt. Preload a skill with skills_to_expand_at_start; leave a "
            "server's tools to meiva.help(meiva.mcps.<server>)",
            path,
        )
    return list(plan.paths)


# meiva:note
# The configured entries this window's SDK reference will not carry, asked of the same plan the
# reference itself is rendered from (`effective_sdk_expand`), so the answer cannot disagree with
# what rendered. It leaves out `UNRESOLVED` on purpose: an entry this process does not serve looks
# exactly like a namespace that this process does not serve, and a note that fired for every such entry would
# be noise in every window. Silent either way: the renderer owns the warning, this answers the agent.
def skipped_expand_entries(
    configured: Sequence[str],
    *,
    disabled: Sequence[str],
) -> tuple[SkippedExpand, ...]:
    wanted = effective_sdk_expand(configured, disabled=disabled)
    skipped: list[SkippedExpand] = []
    for path in wanted:
        if disabled_by_sdk_config(path, disabled):
            continue
        _target, kind = read_expand_entry(path)
        if kind is not None and kind is not ExpandSkip.UNRESOLVED:
            skipped.append(SkippedExpand(path, kind))
    return tuple(skipped)


def read_expand_warnings(slices: AgentSlices) -> tuple[SkippedExpand, ...]:
    return skipped_expand_entries(
        slices.read("agent", "sdk_expand_in_system_prompt"),
        disabled=effective_sdk_disable(slices.prompt.sdk_disable),
    )


def discover_all_namespaces(disabled: Sequence[str]) -> list[str]:
    import meiva
    from meiva.sdk_surface.introspection.discovery import agent_visible_names

    discovered: list[str] = []

    def _collect(parent: ModuleType, prefix: str) -> None:
        for name in agent_visible_names(parent):
            full = f"{prefix}.{name}" if prefix else name
            if full in CAPABILITY_SURFACES or disabled_by_sdk_config(full, disabled):
                continue
            attr = getattr(parent, name, None)
            if inspect.ismodule(attr) or isinstance(attr, SimpleNamespace):
                discovered.append(full)

                if inspect.ismodule(attr) and hasattr(attr, "__all_for_meiva__"):
                    _collect(attr, full)

    _collect(meiva, "")
    return sorted(discovered)


def render_expanded_reference(
    paths: Sequence[str],
    *,
    disabled: Sequence[str],
    model: str,
    catalog: ModelCatalog,
    report: bool,
) -> str:
    from meiva.sdk_surface.introspection.help import ModelHelpProfile
    from meiva.sdk_surface.introspection.help import render as render_help

    profile = ModelHelpProfile.for_model(model, catalog=catalog)

    logger = logging.getLogger(__name__)
    pieces: list[str] = []
    seen_targets: set[int] = set()
    for path in paths:
        if disabled_by_sdk_config(path, disabled):
            continue
        target, skipped = read_expand_entry(path)
        if skipped is ExpandSkip.UNRESOLVED:
            if report:
                logger.warning(
                    "sdk_expand_in_system_prompt: meiva.%s does not resolve and is not covered "
                    "by MEIVA_SDK_DISABLE (typo, or a plugin namespace whose plugin is not "
                    "loaded?), skipping",
                    path,
                )
            continue
        if skipped is ExpandSkip.MISSING_MEMBER:
            if report:
                logger.warning(
                    "sdk_expand_in_system_prompt: meiva.%s names no member of that namespace "
                    "(typo?), skipping",
                    path,
                )
            continue
        if skipped is ExpandSkip.NOT_A_TARGET:
            if report:
                logger.warning(
                    "sdk_expand_in_system_prompt: meiva.%s is not an SDK target (a module or "
                    "namespace, a routine, a class, or a documented constant), skipping",
                    path,
                )
            continue
        if id(target) in seen_targets:
            if report:
                logger.warning(
                    "sdk_expand_in_system_prompt: %r resolves to an already-expanded "
                    "namespace; rendering once. The expand list should be deduped, so a "
                    "duplicate points at a polluted list (a stray plugin sdk expansion or "
                    "cross-test global-state leak). effective list was %r",
                    path,
                    list(paths),
                )
            continue
        seen_targets.add(id(target))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            render_help(target, compact_classes=True, profile=profile)
        pieces.append(fence_sdk_stub(buf.getvalue()))
    if not pieces:
        return ""
    body = "\n\n".join(pieces)
    return f"# Expanded SDK reference\n\nFull contracts for your most-used namespaces.\n\n{body}"


def _overview() -> str:
    """Render the live namespace index without applying a model-specific filter."""
    import meiva
    from meiva.sdk_surface.introspection.help import ModelHelpProfile
    from meiva.sdk_surface.introspection.help import render as render_help

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        render_help(meiva, profile=ModelHelpProfile())
    return fence_sdk_stub(buf.getvalue())


def render_configured_reference(
    slices: AgentSlices, *, catalog: ModelCatalog, disabled: Sequence[str]
) -> str:
    wanted = effective_sdk_expand(
        slices.read("agent", "sdk_expand_in_system_prompt"), disabled=disabled
    )
    if not wanted:
        return ""
    return render_expanded_reference(
        wanted, disabled=disabled, model=slices.brain.llm_model, catalog=catalog, report=True
    )


def read_prompt_sdk(
    slices: AgentSlices,
    *,
    catalog: ModelCatalog,
    home: Path,
    user_home: Path,
    workspace: Path | None = None,
) -> PromptSdk:
    overview = _overview() if slices.read("agent", "prompt_sdk_overview_enabled") else None
    live = read_live_sdk(slices.prompt, home=home, user_home=user_home, workspace=workspace)
    reference = render_configured_reference(slices, catalog=catalog, disabled=live.view.disabled)
    return PromptSdk(overview, live, reference)


def coding_tool_stubs(slices: AgentSlices) -> tuple[str, ...]:
    """Read the coding plugin's namespace docs that the expanded reference does not carry."""
    import meiva

    expanded = set(
        effective_sdk_expand(
            slices.read("agent", "sdk_expand_in_system_prompt"),
            disabled=effective_sdk_disable(slices.prompt.sdk_disable),
        )
    )
    pieces: list[str] = []
    for name, mod in (
        ("cwd", object_of(getattr, meiva, "cwd")),
        ("files", meiva.files),
        ("shell", meiva.shell),
    ):
        if name in expanded:
            continue
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            meiva.help(mod)
        pieces.append(fence_sdk_stub(buf.getvalue()))
    return tuple(pieces)
