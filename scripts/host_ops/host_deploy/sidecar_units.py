"""The launch recipe of a managed sidecar a host does not run yet, and the refusals that guard it.

`cutover_bootstrap` migrates plists it finds; this module answers the other question: a host the
fleet config says should run a sidecar but has no plist for. Binary units (the LGTM backends and the
collector) get the argv the observability tooling renders for them, so they read the config and
data directories already on the host; memory units get explicit launch arguments from the fleet
config. Nothing here touches a machine except through the `probe` it is handed.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from services.agent_runner.host_deploy.plist import BINARY_KINDS

from .fleet_services import (
    COLLECTOR_KIND,
    LGTM_KINDS,
    MEMORY_KINDS,
    FleetServices,
    memory_args,
)

Probe = Callable[[str], bool]


@dataclass(frozen=True, slots=True)
class UnitRecipe:
    args: tuple[str, ...]
    env: dict[str, str]
    working_directory: Path | None
    missing: tuple[str, ...]


def lgtm_refusal(services: FleetServices, host: str, kinds: set[str]) -> str | None:
    """Why `host` may not keep the LGTM units it runs, or None.

    Exactly one host runs LGTM, and the fleet config names it; a second station, or a station the
    fleet config does not know, is refused rather than silently adopted.
    """
    found = sorted(kind for kind in kinds if kind in LGTM_KINDS)
    if not found or services.lgtm_host == host:
        return None
    if services.lgtm_host is None:
        return f"runs {', '.join(found)} but the fleet config has no services.lgtm_host"
    return f"runs {', '.join(found)} but services.lgtm_host is {services.lgtm_host!r}"


def _binary_recipe(kind: str, node: str, home: Path, *, station: bool, probe: Probe) -> UnitRecipe:
    # Imported here: the renderer pulls the whole observability CLI, which fleet planning without
    # a binary unit never needs.
    from scripts.host_ops.metaharness_observability import build_launchd_specs

    specs = build_launchd_specs(
        node_name=node, node_home=home, legacy_home=home, role="station" if station else "peer"
    )
    wanted = kind.removeprefix("lgtm-") if kind != COLLECTOR_KIND else COLLECTOR_KIND
    spec = next(s for s in specs if s.label.rsplit(".", 1)[-1] == wanted)
    argv = spec.program_arguments
    paths = [argv[0]] + [
        a.split("=", 1)[-1] for a in argv[1:] if a.split("=", 1)[-1].startswith("/")
    ]
    missing = tuple(p for p in dict.fromkeys(paths) if not probe(p))
    return UnitRecipe(argv, dict(spec.environment), spec.working_directory, missing)


def recipe_for(
    kind: str, node: str, home: Path, services: FleetServices, *, station: bool, probe: Probe
) -> UnitRecipe:
    if kind in BINARY_KINDS:
        return _binary_recipe(kind, node, home, station=station, probe=probe)
    if kind in MEMORY_KINDS and services.memory is not None:
        return UnitRecipe(tuple(memory_args(kind, home, services.memory)), {}, None, ())
    raise ValueError(f"no launch recipe for sidecar kind {kind!r}")


def shell_probe(run: Callable[[str], int]) -> Probe:
    """A probe that asks the host whether a path exists, through its shell runner."""
    return lambda path: run(f"test -e {shlex.quote(path)}") == 0
