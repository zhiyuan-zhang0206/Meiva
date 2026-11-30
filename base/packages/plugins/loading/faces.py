"""Load enabled SDK, Native, or External faces and assemble the selected registry."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from base.packages.plugin_config_contracts import PluginConfigImages
from base.packages.plugin_config_images import DiskPluginConfigImages
from base.packages.plugins import enable_config as plugins_cfg
from base.packages.plugins import load_report
from base.packages.plugins.extensions import ExtensionRegistry
from base.packages.plugins.loading import (
    ExternalPreparationUnavailableError as ExternalPreparationUnavailableError,
)
from base.packages.plugins.loading import FaceMode, StateGate
from base.packages.plugins.loading.discovery import (
    FACE_MODULE,
    PREPARATION_MODULE,
    SURFACE_MODULE,
    discovered_and_config,
    enabled_plugin_dirs,
    pkg_of,
)
from base.packages.plugins.loading.plugin_loader import safe_load_plugin_module
from base.packages.plugins.loading.preparation_guard import ExternalImportBoundary
from base.packages.plugins.loading.registry import ALL_FACES, SURFACE_FACES, build_registry
from base.packages.plugins.manifest import load_manifest

_FACES = {
    FaceMode.SURFACE: SURFACE_FACES,
    FaceMode.NATIVE: ALL_FACES,
    FaceMode.EXTERNAL: (*SURFACE_FACES, PREPARATION_MODULE),
}


def _external_report(report: load_report.Reporter | None) -> load_report.Reporter:
    def refuse(name: str, exc: BaseException) -> None:
        if report is not None:
            report(name, exc)
        raise ExternalPreparationUnavailableError(f"{name}: {exc}") from exc

    return refuse


def _require_external_face(name: str, plugin_dir: Path) -> None:
    manifest = load_manifest(plugin_dir)
    requires_face = (plugin_dir / f"{FACE_MODULE}.py").exists() or any(
        manifest.contributions.get(key)
        for key in ("hooks", "systemPromptSections", "compactReminderSections", "preparationHooks")
    )
    if requires_face and not (plugin_dir / f"{PREPARATION_MODULE}.py").is_file():
        raise ExternalPreparationUnavailableError(
            f"{name}: its runtime declarations require {PREPARATION_MODULE}.py in External mode"
        )


def _load_face(
    name: str,
    plugin_dir: Path,
    *,
    pkg: str,
    module: str,
    report: load_report.Reporter | None = None,
) -> None:
    """Import one of a plugin's optional faces when it ships one.

    Same by-path loader and fail-soft containment as the surface: a face whose
    module body raises is reported and skipped without taking down the plugin
    (the surface stays loaded).
    """
    face_py = plugin_dir / f"{module}.py"
    if not face_py.exists():
        return
    safe_load_plugin_module(face_py, name=name, pkg=pkg, module=module, report=report)


@dataclass(frozen=True)
class LoadedExtensions:
    """What a load produced: the enable config and the registry of the plugins admitted."""

    config: plugins_cfg.PluginsConfig
    registry: ExtensionRegistry
    config_images: PluginConfigImages


def _load_selected_faces(
    enabled: Sequence[tuple[str, Path]],
    faces: tuple[str, ...],
    *,
    report: load_report.Reporter | None,
    boundary: ExternalImportBoundary | None,
    guard_surface: bool,
) -> list[tuple[str, Path]]:
    loaded: list[tuple[str, Path]] = []
    for name, plugin_dir in enabled:
        try:
            with boundary.for_plugin(name) if boundary is not None else nullcontext():
                pkg = pkg_of(plugin_dir)
                if (
                    safe_load_plugin_module(
                        plugin_dir / f"{SURFACE_MODULE}.py", name=name, pkg=pkg, report=report
                    )
                    is None
                ):
                    continue
                for face in faces[1:]:
                    _load_face(name, plugin_dir, pkg=pkg, module=face, report=report)
        except ExternalPreparationUnavailableError as exc:
            if not guard_surface:
                raise
            load_report.reporter(report)(name, exc)
            continue
        loaded.append((name, plugin_dir))

    return loaded


def import_faces(
    *,
    mode: FaceMode = FaceMode.NATIVE,
    report: load_report.Reporter | None = None,
    validate_state: StateGate | None = None,
    guard_surface: bool = False,
    home: Path,
) -> LoadedExtensions:
    """Load only the faces allowed by the selected execution mode.

    External refuses unavailable preparation before loading any legacy runtime face.
    Native and SDK-only loads keep per-plugin fail-soft containment.
    """
    mode = FaceMode(mode)
    faces = _FACES[mode]
    config_images = DiskPluginConfigImages(home.resolve())
    if guard_surface and mode is not FaceMode.SURFACE:
        raise ValueError("guard_surface applies to the shared SDK surface")
    boundary = ExternalImportBoundary() if mode is FaceMode.EXTERNAL or guard_surface else None
    strict = _external_report(report) if mode is FaceMode.EXTERNAL else None
    discovered, config = discovered_and_config(report, home=home, enabled_missing=strict)
    if strict is not None:
        report = strict

    enabled = [
        (name, discovered[name]) for name in sorted(config.plugins) if config.plugins[name].enabled
    ]
    if mode is FaceMode.EXTERNAL:
        for name, plugin_dir in enabled:
            _require_external_face(name, plugin_dir)

    loaded = _load_selected_faces(
        enabled, faces, report=report, boundary=boundary, guard_surface=guard_surface
    )

    registry = build_registry(
        faces,
        report,
        validate_state=validate_state,
        home=home,
        plugin_dirs=loaded if boundary is not None else None,
        external_boundary=boundary,
    )
    return LoadedExtensions(config, registry, config_images)


def load_agent_faces(*, home: Path, mode: FaceMode) -> None:
    """Upgrade already loaded SDK surfaces to the explicitly selected runtime face."""
    mode = FaceMode(mode)
    faces = _FACES[mode]
    if len(faces) == len(SURFACE_FACES):
        return
    face = faces[-1]
    if mode is FaceMode.EXTERNAL:
        _ = import_faces(home=home, mode=mode)
        return
    for name, plugin_dir in enabled_plugin_dirs(home=home):
        pkg = pkg_of(plugin_dir)
        if f"{pkg}.{name}.{SURFACE_MODULE}" not in sys.modules:
            continue
        if f"{pkg}.{name}.{face}" not in sys.modules:
            _load_face(name, plugin_dir, pkg=pkg, module=face)
