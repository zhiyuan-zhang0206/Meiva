"""The units an activation is given, made here from a typed deploy config."""

import plistlib
from pathlib import Path

from pydantic import TypeAdapter

from meiva_meta_harness.host_deploy.config import LocalDeployConfig
from meiva_meta_harness.host_deploy.host_units import HostUnits, RenderedUnit
from meiva_meta_harness.host_deploy.plist import (
    make_unit_context,
    render_unit_content,
    selected_unit_kinds,
    unit_label,
)

LAUNCHERS = {"node_entry.py": "# new node entry\n", "web_entry.py": "# new web entry\n"}


def units_of(deploy: LocalDeployConfig, *, home: Path, user_home: Path, agents: Path) -> HostUnits:
    context = make_unit_context(
        host_home=home,
        user_home=user_home,
        config_path=home / "host.json",
        node="mini",
        deploy=deploy,
        agents_dir=agents,
    )
    return HostUnits(
        units=tuple(
            RenderedUnit(
                kind=kind,
                label=unit_label(kind, context),
                plist=render_unit_content(kind, context).decode(),
            )
            for kind in selected_unit_kinds(context)
        ),
        launchers=LAUNCHERS,
        problems={},
    )


HELPER_PREFIX = (
    "/test/MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper",
    "--run",
    "--",
)


def wrap_units(units: HostUnits) -> HostUnits:
    wrapped: list[RenderedUnit] = []
    for unit in units.units:
        definition = dict(unit.definition())
        argv = TypeAdapter(list[str]).validate_python(definition["ProgramArguments"])
        definition["ProgramArguments"] = [*HELPER_PREFIX, *argv]
        wrapped.append(
            RenderedUnit(
                kind=unit.kind, label=unit.label, plist=plistlib.dumps(definition).decode()
            )
        )
    return HostUnits(units=tuple(wrapped), launchers=units.launchers, problems=units.problems)
