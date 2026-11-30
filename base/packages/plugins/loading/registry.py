from __future__ import annotations

import sys
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path

from pydantic import BaseModel

from base.host.boundary.untyped import object_of
from base.packages.plugins import load_report
from base.packages.plugins.config_face import CONFIG_FACE
from base.packages.plugins.extensions import ExtensionRegistry, PluginContributions
from base.packages.plugins.gate import check_manifest
from base.packages.plugins.loading import StateGate
from base.packages.plugins.loading.discovery import (
    FACE_MODULE,
    PREPARATION_MODULE,
    SURFACE_MODULE,
    enabled_plugin_dirs,
    pkg_of,
)
from base.packages.plugins.loading.preparation_guard import ExternalImportBoundary
from base.packages.plugins.manifest import load_manifest
from base.telemetry import report_sink_failure

SURFACE_FACES: tuple[str, ...] = (SURFACE_MODULE, CONFIG_FACE)
_PLUGIN_PACKAGES = frozenset({"meiva_builtins.plugins", "plugins"})
ALL_FACES: tuple[str, ...] = (*SURFACE_FACES, FACE_MODULE)

FACE_KEYS: dict[str, tuple[str, ...]] = {
    SURFACE_MODULE: ("sdkNamespaces", "sdkWraps"),
    CONFIG_FACE: ("config",),
    PREPARATION_MODULE: ("preparationHooks", "compactReminderSections"),
    FACE_MODULE: ("hooks", "systemPromptSections", "compactReminderSections"),
}


# meiva:note
# One plugin as this process loaded it: what it declared, and which faces produced that. `faces` is the
# gate's scope; a face the caller asked for but this process never imported (a child loads surfaces
# only) contributes nothing, so the gate judges a plugin only on the faces whose declaration it sees.
@dataclass(frozen=True)
class PluginDeclaration:
    name: str
    plugin_dir: Path
    contributions: PluginContributions
    faces: tuple[str, ...]

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(key for face in self.faces for key in FACE_KEYS.get(face, ()))


def _declared(plugin: str, face: str, contribute: object) -> PluginContributions:
    if not callable(contribute):
        raise TypeError(f"{plugin}.{face}: contribute is not callable")
    contributions = object_of(contribute)
    if not isinstance(contributions, PluginContributions):
        raise TypeError(
            f"{plugin}.{face}.contribute() returned {type(contributions).__name__}, "
            "not PluginContributions"
        )
    if face == PREPARATION_MODULE:
        names = {hook.name for hook in contributions.preparation}
        if len(names) != len(contributions.preparation):
            raise ValueError(f"{plugin}.{face}: duplicate preparation hook name")
        remainder = replace(
            contributions, preparation=(), compact_reminder_sections=(), harness_contributions=()
        )
        if remainder != PluginContributions():
            raise ValueError(
                f"{plugin}.{face}: only preparation and harness contributions are allowed"
            )
    elif contributions.preparation:
        raise ValueError(f"{plugin}.{face}: preparation hooks require an External face")
    return contributions


def _selected_declaration(
    name: str, plugin_dir: Path, face: str, *, boundary: ExternalImportBoundary | None
) -> PluginContributions | None:
    external_face = face == PREPARATION_MODULE
    if external_face and not (plugin_dir / f"{face}.py").is_file():
        return None
    module = sys.modules.get(f"{pkg_of(plugin_dir)}.{name}.{face}")
    contribute = object_of(getattr, module, "contribute", None)
    if contribute is None:
        if external_face:
            raise ValueError(f"{name}.{face}: missing contribute()")
        return None
    with boundary.for_plugin(name) if boundary is not None else nullcontext():
        declared = _declared(name, face, contribute)
    if boundary is not None and (
        declared.before_turn
        or declared.state
        or declared.context_notes
        or declared.system_prompt_sections
    ):
        raise ValueError(f"{name}.{face}: Native contributions are unavailable in External mode")
    if boundary is not None:
        return _guarded_contributions(boundary, name, declared)
    return declared


def _guarded_contributions(
    boundary: ExternalImportBoundary, name: str, contributions: PluginContributions
) -> PluginContributions:
    return replace(
        contributions,
        preparation=tuple(
            replace(
                hook,
                prepare=boundary.guard(name, hook.prepare),
                plan=None if hook.plan is None else boundary.guard(name, hook.plan),
                settle=None if hook.settle is None else boundary.guard(name, hook.settle),
                apply_effect=(
                    None if hook.apply_effect is None else boundary.guard(name, hook.apply_effect)
                ),
            )
            for hook in contributions.preparation
        ),
        harness_contributions=tuple(
            replace(
                handoff,
                sections=tuple(boundary.guard(name, fn) for fn in handoff.sections),
                refreshes=tuple(boundary.guard(name, fn) for fn in handoff.refreshes),
            )
            for handoff in contributions.harness_contributions
        ),
        compact_reminder_sections=tuple(
            boundary.guard(name, fn) for fn in contributions.compact_reminder_sections
        ),
        sdk_wraps=tuple(
            replace(wrap, wrapper=boundary.guard(name, wrap.wrapper))
            for wrap in contributions.sdk_wraps
        ),
        skill_sources=tuple(boundary.guard(name, fn) for fn in contributions.skill_sources),
    )


# meiva:link base/packages/plugins/docs/runtime-contributions.md
# meiva:note
# Declare each enabled plugin from the faces of `faces` this process has already imported. A face is
# listed only when its module is present and its `contribute()` ran, so the answer is what this process
# can actually see, not what the caller asked for.
def declarations(
    faces: Sequence[str] = ALL_FACES,
    report: load_report.Reporter | None = None,
    *,
    home: Path,
    plugin_dirs: Sequence[tuple[str, Path]] | None = None,
    external_boundary: ExternalImportBoundary | None = None,
) -> list[PluginDeclaration]:
    if PREPARATION_MODULE in faces and external_boundary is None:
        raise ValueError("External declarations require their loader's import boundary")
    found: list[PluginDeclaration] = []
    enabled = enabled_plugin_dirs(report, home=home) if plugin_dirs is None else plugin_dirs
    for name, plugin_dir in enabled:
        merged: PluginContributions | None = None
        loaded: list[str] = []
        try:
            load_manifest(plugin_dir)
            for face in faces:
                declared = _selected_declaration(name, plugin_dir, face, boundary=external_boundary)
                if declared is None:
                    continue
                merged = declared if merged is None else merged.merged(declared)
                loaded.append(face)
        except Exception as exc:
            load_report.reporter(report)(name, exc)
            continue
        if merged is not None:
            found.append(PluginDeclaration(name, plugin_dir, merged, tuple(loaded)))
    return found


def loaded_state_classes() -> frozenset[type[BaseModel]]:
    classes: set[type[BaseModel]] = set()
    for dotted, module in tuple(sys.modules.items()):
        parts = dotted.split(".")
        if parts[-1] != FACE_MODULE or ".".join(parts[:-2]) not in _PLUGIN_PACKAGES:
            continue
        contribute = object_of(getattr, module, "contribute", None)
        if contribute is None:
            continue
        try:
            classes.update(_declared(parts[-2], FACE_MODULE, contribute).state)
        except Exception as exc:
            report_sink_failure(
                f"plugin {parts[-2]} agent_runtime face (its state classes are missing "
                "from the serializer allowlist)",
                exc,
            )
    return frozenset(classes)


# meiva:link base/packages/plugins/docs/runtime-contributions.md
# meiva:note
# Admit the enabled plugins whose manifest agrees with the faces this process loaded. Each plugin is
# judged against its own faces alone (`PluginDeclaration.keys`), so asking for every face does not make
# a process gate a face it never imported.
def build_registry(
    faces: Sequence[str] = ALL_FACES,
    report: load_report.Reporter | None = None,
    *,
    validate_state: StateGate | None = None,
    home: Path,
    plugin_dirs: Sequence[tuple[str, Path]] | None = None,
    external_boundary: ExternalImportBoundary | None = None,
) -> ExtensionRegistry:
    admitted: list[tuple[str, PluginContributions]] = []
    for declaration in declarations(
        faces, report, home=home, plugin_dirs=plugin_dirs, external_boundary=external_boundary
    ):
        name, plugin_dir, contributions = (
            declaration.name,
            declaration.plugin_dir,
            declaration.contributions,
        )
        if contributions.state and validate_state is None:
            raise RuntimeError(
                f"plugin {name!r} declares state classes but this load supplied no state gate "
                "(`validate_state`); only a caller that runs agent code can load an agent-runtime face"
            )
        try:
            if contributions.state and validate_state is not None:
                validate_state(ExtensionRegistry(((name, contributions),)))
            check_manifest(name, plugin_dir, contributions, declaration.keys)
        except Exception as exc:
            load_report.reporter(report)(name, exc)
            continue
        admitted.append((name, contributions))
    return ExtensionRegistry(tuple(admitted))
