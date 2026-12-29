"""Reusable instruction packs you read and follow."""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from functools import partial
from pathlib import Path

from base.agents.prompt.profile import display_path
from base.packages.skills.tree import Skill, Tree, flatten, identifier
from base.paths import skills_dir
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.lifecycle import skill_sources
from meiva.sdk_surface.operations.attachments import attachment_transport
from meiva.skills.skill_proxies import Namespace, SkillProxy, node_to_obj

# meiva:note
# Attribution: a `skill_invoked` row at depth `"loaded"` — the only depth the producer writes —
# means the agent READ a skill's SKILL.md file through `meiva.files.read` (see
# `record_skill_invoked_by_path`). `meiva.help` on a skill or a namespace shows its name,
# description and path and reads no body, and resolving a node (`meiva.skills.<name>`) is
# exposure; neither records anything. A read that does not go through `meiva.files.read` (a
# shell `cat`, an external harness's own file tool) is not recorded. `"loaded"` is the only depth
# meiva_self_evolution scores
# (`meiva_builtins/skills/meiva_self_evolution/reference/collect.py:_skills_touched`);
# baseline prompt exposure is not recorded at all.


# Skills load as a **namespace tree mirroring folder structure**: every SKILL.md
# is a leaf node, and the folders above it (under its mount point) are its
# namespace path. Mount points, in order:
#   - `$MEIVA_HOME/skills/` → tree root: the built-in skills the Host copied there when it started
#     (`meiva/support/packages/skills/builtin_copies.py`, named in `.meiva-skills.json`) and the
#     user's own. Every top-level directory loads; dropping one in installs it and deleting it
#     uninstalls it. The code tree the built-ins come from is never scanned, so a home no Host has
#     started on raises `BuiltinSkillsNotInstalledError`.
#   - `<workspace>/skills/` → tree root (optional per-agent private skills; overrides same-named
#     skills in `$MEIVA_HOME/skills/`).
#   - provider roots (a plugin's declared skill_sources) → tree root (runtime, project-local).
#
# Built-ins and user skills are one layer with the built-ins first: a user skill whose name folds
# to a built-in's (`meiva_goal/` beside `meiva-goal/`) is skipped with a warning. A user folder with
# exactly a built-in's name keeps its place, and the Host warns that the built-in is not there.
# Provider roots are later layers and override.
#
# So `~/.meiva/skills/meiva-goal/SKILL.md` → meiva.skills.meiva_goal;
# `~/.meiva/skills/meiva-memory/consolidation/SKILL.md` →
# meiva.skills.meiva_memory.consolidation; `~/.meiva/skills/superpowers/brainstorming/SKILL.md` →
# meiva.skills.superpowers.brainstorming.
#
# A folder is, like a Python package, both a thing and a container:
#   - SKILL.md, no skill-bearing children   → a plain leaf skill (a module).
#   - SKILL.md AND skill-bearing children    → a *root skill* (a package whose
#     `__init__` has a body): the folder is invocable AND a namespace. `meiva.help`
#     on it renders its own SKILL.md, then lists its children.
#   - INDEX.md, no SKILL.md                   → a namespace labelled by an authored
#     description (a package `__init__` with only a docstring). Optional — a bare
#     folder with neither just synthesizes a "contains: …" line.
# A folder never needs both SKILL.md and INDEX.md (SKILL.md's description is the
# label); if both exist the SKILL.md wins.
#
# Two renderings of a skill's location, and one fold between them
# (`base/packages/skills/names.py` — dash is canonical outward, underscore is the Python
# projection inward):
#   - composer / display identifier — `.`-joined dash form:
#     superpowers.brainstorming, coding.tdd, or bare `goal` (see `identifier`).
#   - Python access path — `.`-joined attr form (hyphens→underscores):
#     meiva.skills.superpowers.test_driven_development (see `target`).
# Every dash/underscore comparison in this module goes through `match_key`, so a
# legacy underscore directory and its dash spelling are one name — which is also
# why only the first of two directories that fold together loads.
#
# A dot-prefixed (hidden) top-level directory of `~/.meiva/skills/` never loads.
# The scan is the shared, mtime-cached SkillIndex (doorplate ⑤) — see meiva/support/packages/skills/index.py.
# Frontmatter requires name + description; other files in a skill dir are read
# by the agent via meiva.files.read.


# Plugin-contributed skill-root providers: the installed list lives in
# `meiva.sdk_surface.lifecycle.skill_sources` (framework-internal, written only by `meiva.sdk_surface.lifecycle.install`), off
# this disable-able `meiva.skills` module.


def _provider_roots() -> list[Path]:
    """Flatten all registered providers' roots into one list (scan order)."""
    return skill_sources.roots()


# meiva:note
# The full namespace tree of `home`: its `skills/`, the optional agent `workspace/skills/` (which
# overrides same-named entries under `home`), and the provider roots. `show` writes a skill's
# folder as the text an agent is shown. The agent host, which holds no process context, scans with
# the homes its turn context carries.
def scan_under(home: Path, *, show: Callable[[Path], str], workspace: Path | None = None) -> Tree:
    from meiva.skills.skill_index import scan_tree

    home_skills = skills_dir(home)
    roots = _provider_roots()
    if workspace is not None:
        agent_skills = skills_dir(workspace)
        if agent_skills != home_skills:
            roots = [agent_skills, *roots]
    return scan_tree(home_skills, roots, show=show)


# meiva:note
# Every skill under `home` and optional agent `workspace`, flattened (what `names()` returns for
# the bound context's home and workspace).
def names_under(
    home: Path, *, show: Callable[[Path], str], workspace: Path | None = None
) -> list[Skill]:
    return flatten(scan_under(home, show=show, workspace=workspace))


# meiva:note
# The full namespace tree of this process's home and workspace: the bound context's, or, in a tool
# process of an external harness (which binds none), the one its environment names (workspace from
# the host SDK identity). That process does not know which harness started it, and Antigravity's
# file tool refuses `~`, so it shows full paths.
def _scan_tree() -> Tree:
    external_home = attachment_transport.external_tool_home()
    if external_home is not None:
        return scan_under(
            external_home,
            show=str,
            workspace=attachment_transport.external_tool_workspace(),
        )
    context = process_context.current_context()
    return scan_under(
        context.require_meiva_home(),
        show=partial(display_path, home=context.require_user_home(), harness=context.harness),
        workspace=None if context.identity is None else context.identity.workspace,
    )


def names() -> list[Skill]:
    return flatten(_scan_tree())


def record_skill_invoked_by_path(path: str | Path) -> bool:
    """Record the `skill_invoked` attribution for a SKILL.md file read.

    Reading the file is the one way a skill body reaches the agent (`meiva.help` shows only
    name, description and path). `meiva.files.read` routes here, after it has resolved the path
    against the agent's workspace. Only a loaded skill's own SKILL.md
    qualifies (a SKILL.md outside the mount roots is not a skill the agent
    loaded). Returns whether a matching skill was found and attributed.

    Raises:
        ValueError: `path` is not absolute; the caller resolves it first (`~` and
            the workspace), so a relative path is not anchored at whatever the
            working directory is.
    """
    p = Path(path)
    if not p.is_absolute():
        raise ValueError(f"a skill file path must be absolute, got {str(path)!r}")
    if p.name != "SKILL.md":
        return False
    for skill in names():
        if Path(skill["path"]) == p.parent:
            _record_skill_invoked(skill)
            return True
    return False


def _record_skill_invoked(skill: Skill) -> None:
    """Record that this agent read this skill's SKILL.md: one `skill_invoked` audit event
    at the `"loaded"` depth, written to the process log at the moment of the file read.
    Every SKILL.md read is one event. Skipped outside an agent process (no identity to
    attribute to) and in a process with no bound context.
    """
    from meiva.sdk_surface.context.process.agent_identity import require_agent_id

    context = process_context.ambient_context()
    try:
        agent = require_agent_id(context)
    except RuntimeError:
        return
    if context is None:
        return

    from base import telemetry
    from base.api_contracts.host.capabilities.agent.caller_identity import caller_payload

    telemetry.emit(
        "audit",
        "skill_invoked",
        agent_id=agent,
        source="self",
        attributes=caller_payload(
            "self",
            {"skill": skill["name"], "identifier": identifier(skill), "invocation_depth": "loaded"},
        ),
    )


def __getattr__(name: str) -> SkillProxy | Namespace:
    """Module `__getattr__` hook: `meiva.skills.<attr>` lazily returns a skill
    proxy (leaf) or a namespace node whose own attrs descend the tree.

    Raises:
        AttributeError: no such top-level skill or namespace (so
            `hasattr(meiva.skills, 'x')` returns False rather than throwing).
    """
    if name.startswith("_") or name == "skill_index":
        # `skill_index` is the lazily imported scan module: the import system asks for it here
        # before loading it, and answering would scan the tree for nothing.
        raise AttributeError(name)
    tree = _scan_tree()
    if name not in tree:
        raise AttributeError(f"meiva.skills has no {name!r} (available: {sorted(tree)})")
    return node_to_obj(name, tree[name])


def __dir__() -> list[str]:
    """`dir(meiva.skills)` returns top-level skill attrs + namespace names.

    Parse failures propagate (fail-fast); don't silently hide broken skills.
    """
    return sorted(_scan_tree())


class _SkillsModule(types.ModuleType):
    """The class of the `meiva.skills` module object itself.

    Its only job is to carry `__all_for_meiva__` as a property. That name is the
    curated agent-visible surface every `meiva.help()` render and the SDK-expand
    discovery read through `agent_visible_names`, and it must be computed
    from the live skill tree — but `agent_visible_names` reads it with
    `getattr_static`, which sees class attributes and never a PEP 562 module
    `__getattr__`. A property on the module's own class is the same shape
    `meiva.mcps._ServerProxy` uses for its tool list. Without it the render falls
    back to walking `dir()`, which is uncurated by construction: whatever the
    module happens to expose, filtered by heuristics rather than declared.
    """

    @property
    def __all_for_meiva__(self) -> list[str]:
        """Top-level skill and namespace names — the index a bare
        `meiva.help(meiva.skills)` renders: per entry its path, description and the
        file or folder to read. Nothing below the top level is expanded; `meiva.help(meiva.skills.<name>)`
        shows one entry and its direct children. A process with neither an SDK context nor the Host's
        SDK socket (a bare `import meiva`) has no home to scan and lists nothing."""
        try:
            return sorted(_scan_tree())
        except process_context.ContextOutsideProcessError:
            return []


sys.modules[__name__].__class__ = _SkillsModule
