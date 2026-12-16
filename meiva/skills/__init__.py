"""Reusable instruction packs you read and follow."""

from __future__ import annotations

import sys
import types
from collections.abc import Mapping
from pathlib import Path
from typing import TypeGuard

from base.packages.skills.tree import Skill, Tree, flatten, identifier
from base.paths import skills_dir
from meiva.sdk_surface import process_context, skill_sources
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
# namespace path. Mount points:
#   - ~/.meiva/skills/                          → tree root (install-registry gated)
#   - provider roots (a plugin's declared skill_sources)  → tree root (runtime, project-local)
#
# `~/.meiva/skills/` is THE load dir: repo skills (`<repo>/meiva_builtins/skills/<group>/*`) and plugin
# skills (`<repo>/meiva_builtins/plugins/<p>/skills/*`, `~/.meiva/plugins/<p>/skills/*`) are
# synced into it by the skills converge step (`cli/commands/extensions/skills_sync.py`,
# run by `meiva start` / the fleet update / `meiva converge`); they are not mounted from
# their source trees. A plugin's skills sync under its name
# (`~/.meiva/skills/<p>/…`), so the namespace layer survives as plain folder
# structure. The agent never sees "plugins" — only a skill tree whose shape is
# the folder shape.
#
# So `~/.meiva/skills/meiva-goal/SKILL.md` → meiva.skills.meiva_goal (bare);
# `~/.meiva/skills/coding/tdd/SKILL.md` → meiva.skills.coding.tdd;
# `~/.meiva/skills/superpowers/brainstorming/SKILL.md` →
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
# why two directories that fold together are refused (`SkillNameCollision`).
#
# Loading from `~/.meiva/skills/` is gated by the install registry
# (loadable_skill_names): a top-level directory with no enabled registry entry —
# hand-copied, or tracked but disabled — is silently ignored (register with
# `meiva skill register <name>`), and an enabled package whose manifest excludes
# this host (`engines.meiva` / `requires_commit`) is dropped too, with the reason
# visible in `meiva packages status`. Keeps stray copies from silently loading.
# Provider roots are scanned last (override). The scan is the shared,
# mtime-cached SkillIndex (doorplate ⑤) — see base/packages/skills/index.py.
# Frontmatter requires name + description; other files in a skill dir are read
# by the agent via meiva.files.read.


# Plugin-contributed skill-root providers: the installed list lives in
# `meiva.sdk_surface.skill_sources` (framework-internal, written only by `meiva.sdk_surface.install`), off
# this disable-able `meiva.skills` module.


def _provider_roots() -> list[Path]:
    """Flatten all registered providers' roots into one list (scan order)."""
    return skill_sources.roots()


# meiva:note
# The full namespace tree of `home`: its `skills/` (install-registry gated) plus the provider
# roots; the scan itself is `skill_index.scan_tree`, which takes all three as arguments. The agent
# host, which holds no process context, scans with the home its turn context carries.
def scan_under(home: Path, *, environ: Mapping[str, str]) -> Tree:
    from base.packages.extensions.install_registry import loadable_skill_names
    from meiva.skills.skill_index import scan_tree

    return scan_tree(
        skills_dir(home), loadable_skill_names(home=home, environ=environ), _provider_roots()
    )


# meiva:note
# Every skill under `home`, flattened (what `names()` returns for the bound context's home).
# `environ` is what the install registry's host-contract gate runs `git` under: the scan itself
# reads no process state, so the caller names it (`require_environ()`, `HostPolicy.environ`).
def names_under(home: Path, *, environ: Mapping[str, str]) -> list[Skill]:
    return flatten(scan_under(home, environ=environ))


# meiva:note
# The full namespace tree of the bound context's home.
def _scan_tree() -> Tree:
    context = process_context.current_context()
    return scan_under(context.require_meiva_home(), environ=context.require_environ())


def skills_in(roots: list[Path]) -> list[Skill]:
    """Scan the given roots (mounted bare at the tree root, no overlay gating)
    and return their skills, sorted. Used for project-local provider roots.

    Same parse + fail-fast semantics as the full scan. A shared `seen_hashes`
    set prevents duplicate entries across the given roots.
    """
    from meiva.skills.skill_index import skills_in as scan_roots

    return scan_roots(roots)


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


def _is_state_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _note_skill_read(skill_identifier: str) -> None:
    """Hand the identifier of a skill whose body was just read to the exec turn's state update,
    so the agent host knows which skills are already in this context window (skill recall
    does not offer them again).

    The same single point as the `skill_invoked` audit, so every recorded read is covered. Plain strings only: this runs in the exec child, which must not import the
    agent state classes or the model stack. Outside an exec turn there is no state update to
    carry it and the read is not noted; a `skill_reads` value that is not a list — agent code
    wrote the channel by hand — drops the note too, because a skill read must hand the body
    over whatever the state channel holds."""

    if not process_context.in_exec_turn():
        return
    update = process_context.get_state_update()
    if not _is_state_dict(update):
        return  # agent code replaced the slot; the exec child reports that at exit
    reads = update.get("skill_reads", [])
    if not isinstance(reads, list):
        return
    if skill_identifier not in reads:
        update["skill_reads"] = [*reads, skill_identifier]


def _record_skill_invoked(skill: Skill) -> None:
    """Record that this agent read this skill's SKILL.md: one `skill_invoked` audit event
    at the `"loaded"` depth (the only depth the producer writes), written at the
    moment of the file read through the audit-event path (`audit_events` row in
    Postgres, then the unified stream). Nothing is buffered or deduplicated in
    this process: every SKILL.md read is one event, and the consumer
    (`meiva_self_evolution`'s `_skills_touched`) reads the set of skills, not row
    counts. Skipped outside an agent process (no identity to attribute to) and in a
    context whose clients carry no database handle factory.

    Attribution must never take an agent down, so the write is the *reported*
    kind: a failed write logs an error with its traceback and emits an
    `audit_write_failed` anomaly event instead of raising.
    """
    from meiva.sdk_surface.agent_identity import require_agent_id

    context = process_context.ambient_context()
    try:
        agent = require_agent_id(context)
    except RuntimeError:
        return
    _note_skill_read(identifier(skill))
    # meiva:note
    # The durable audit row needs a database handle factory a root handed this context; the SDK boot
    # builds none, so a context without one keeps only the in-process read note above.
    if context is None or not context.clients.has_database:
        return

    # Function-local: meiva.sdk_surface.settings is the composition root and pulls the shell stack; only
    # recording needs it, and the gateway's import closure must not (test_gateway_consumer_guard).
    from base.telemetry.audit_events import (
        SkillInvokedPayload,
        prepare_event_log,
        record_audit_reported,
    )
    from meiva.sdk_surface.settings import database

    capture_owner = context.sdk_capture
    producer = context.clients.event_producer()
    machine = context.machine
    record_audit_reported(
        database(),
        prepare_event_log(
            event_type="skill_invoked",
            agent_id=agent,
            source="self",
            machine_reader=None if machine is None else machine.name,
            payload=SkillInvokedPayload(
                skill=skill["name"],
                identifier=identifier(skill),
                invocation_depth="loaded",
            ).model_dump(),
        ),
        producer=producer,
        **({"capture": capture_owner.capture_local_event} if capture_owner is not None else {}),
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
    discovery read through `meiva.agent_visible_names`, and it must be computed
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
        shows one entry and its direct children. A process that holds no SDK context (a host building an installation) has
        no home to scan and lists nothing."""
        return sorted(_scan_tree()) if process_context.ambient_context() is not None else []


sys.modules[__name__].__class__ = _SkillsModule
