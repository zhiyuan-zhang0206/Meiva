"""Grafana dashboard spec suppliers — the plugin side of the render input.

an earlier Task slice S1 (parent #3689). The dashboard renderer
(``base.telemetry.metrics.grafana_dashboard``) is a pure function of its spec lists; this
module collects the plugin specs from the checkout: the
``meiva_builtins/plugins/*/metrics.py`` modules are imported and their ``contribute()``
declarations admitted into a data registry (the inspector's loader pattern, an earlier task).

A module that fails to import or declare is skipped loudly
(``plugin_load_report``) and the remaining plugins still render — never a
half-written dashboard; a declaration is admitted whole or not at all. Suppliers are impure by design (module imports,
filesystem); the renderer stays clean of both.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from base.packages.plugins import data_registry
from base.paths.scratch import ScratchSpace
from base.telemetry.metrics.plugin_metrics import MetricSpec

# ── plugin spec suppliers ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class PluginSpecs:
    """One supplier pass: the collected specs, the plugins that loaded, and the
    plugins that failed to load (already reported and dropped)."""

    specs: list[MetricSpec]
    loaded: list[str]
    failed: list[str]


REPO_PLUGINS_DIR = Path(__file__).resolve().parents[2] / "meiva_builtins" / "plugins"


def _specs_of(faces: list[data_registry.DeclaredFace | None], names: list[str]) -> PluginSpecs:
    """Admit the declarations (`names` are the plugins they came from, in order, `None` = a face
    that failed to load) into one data registry and report the outcome."""
    registry, refused = data_registry.build_data_registry(faces)
    failed = [name for name, face in zip(names, faces, strict=True) if face is None]
    refused_set = set(refused)
    loaded = [
        name
        for name, face in zip(names, faces, strict=True)
        if face is not None and name not in refused_set
    ]
    return PluginSpecs(specs=list(registry.metrics()), loaded=loaded, failed=[*failed, *refused])


def _repo_faces(
    plugins_dir: Path,
) -> tuple[list[data_registry.DeclaredFace | None], list[str]]:
    """Every ``metrics.py`` declaration under `plugins_dir`, fail-soft, with the plugin names."""
    faces: list[data_registry.DeclaredFace | None] = []
    names: list[str] = []
    for metrics_py in sorted(plugins_dir.glob("*/metrics.py")):
        name = metrics_py.parent.name
        names.append(name)
        faces.append(
            data_registry.load_declaration(
                name,
                lambda name=name, path=metrics_py: _import_plugin_metrics(
                    f"meiva_repo_plugins.{name}.metrics", path
                ),
                (metrics_py.parent, data_registry.METRICS_KEY),
            )
        )
    return faces, names


def load_repo_plugin_specs(plugins_dir: Path = REPO_PLUGINS_DIR) -> PluginSpecs:
    """Load every shipped plugin's ``metrics.py`` declaration (`plugins_dir`: the checkout's plugin root).

    Mirrors the inspector's loader (an earlier task PR D): import, fail soft with a
    loud report, and keep going — the module cache makes repeated calls free.
    """
    return _specs_of(*_repo_faces(plugins_dir))


# meiva:note
# Cache-by-name leaves only a first concurrent load exposed, and nothing reaches one: the supplier
# runs from the CLI (`meiva observability render`, the converge provisioning step), a single-threaded
# command process, and a `metrics.py` declares `MetricSpec` values rather than Pydantic models, so
# no annotation is resolved through this entry. A server-side supplier appearing later would need
# the lock the two face readers hold.
# meiva:link docs/plugins/module-loading/fixed-name-registration-audit.md
def _import_plugin_metrics(module_name: str, metrics_py: Path) -> ModuleType:
    """Import one plugin's ``metrics.py`` from its file location.

    The module is registered under its synthetic name before execution (the
    standard importlib recipe) so repeated supplier passes reuse the cached
    module; a module that fails leaves neither a ``sys.modules`` entry nor
    partial registrations behind. File-location import (rather than
    ``import_module``) keeps the loader independent of the plugins root being
    an importable package path — the installed trees are unpacked scratch
    directories, and the checkout's root is just another directory to this
    loader.
    """
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, metrics_py)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {metrics_py}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


# meiva:note
# The scratch space is accepted for the callers that still pass one; the checkout supplier needs none.
def collect_plugin_specs(
    plugins_dir: Path = REPO_PLUGINS_DIR,
    *,
    scratch: ScratchSpace,
) -> PluginSpecs:
    """The checkout supplier: the repo plugins, admitted into one data registry (a metric name
    two plugins claim is refused for the second)."""
    del scratch
    faces, names = _repo_faces(plugins_dir)
    return _specs_of(faces, names)


def render_dashboard_json(*, scratch: ScratchSpace) -> tuple[str, tuple[str, ...]]:
    """Render the complete meiva-ops dashboard JSON from the checkout's spec suppliers.

    The one render path shared by the operator command (``meiva observability render``)
    and the converge provisioning step (an earlier task S3). The panels come from the
    checkout's plugins; no installed-plugin registry is read. A plugin that fails to
    load is skipped and reported by its supplier — never a half-written render.

    Returns:
        ``(dashboard_json, failed_plugins)`` — the deterministic serialization
        plus the sorted names of plugins whose metrics module failed to load.
    """
    from base.telemetry.metrics.core import catalog
    from base.telemetry.metrics.grafana_dashboard import render_dashboard, render_to_json

    core_specs = catalog.collect_core_metrics()
    plugins = collect_plugin_specs(scratch=scratch)
    rendered = render_to_json(render_dashboard(core_specs, plugins.specs))
    return rendered, tuple(sorted(plugins.failed))
