# meiva:note
# The launch fact a desktop MCP sidecar (`browser-mcp`, `computer-mcp`) gets from its launcher on
# the command line: the machine the unit serves. Every other tunable of these sidecars is a
# constant in the module that uses it.
#
# `--otlp-endpoint` is still accepted and its value is not read: the host deploy renders it into a
# desktop unit whose environment names `MEIVA_TELEMETRY_OTLP_ENDPOINT`
# (`scripts/host_ops/host_deploy/sidecar_units.py`), and a unit started with an unknown flag would
# not start. The flag goes when the deploy stops rendering it.
# meiva:link services/desktop/browser/docs/operations.md

from __future__ import annotations

import argparse
from dataclasses import dataclass


@dataclass(frozen=True)
class SidecarLaunch:
    """What the launcher named."""

    machine_name: str


# meiva:note
# `required` is for a sidecar that serves a machine (`browser-mcp`, `computer-mcp`); the browser
# unit only hands the flag on to its in-unit `browser-mcp` and takes it optionally.
def add_launch_arguments(parser: argparse.ArgumentParser, *, required: bool) -> None:
    _ = parser.add_argument(
        "--machine-name",
        required=required,
        default=None,
        help="The machine (host.json `node`) this unit serves",
    )
    _ = parser.add_argument("--otlp-endpoint", default=None, help=argparse.SUPPRESS)


def resolve_launch(*, machine_name: str) -> SidecarLaunch:
    """The launch facts the flags name. Raises ValueError for a blank machine name."""
    if not machine_name.strip():
        raise ValueError("--machine-name must name the machine this unit serves")
    return SidecarLaunch(machine_name=machine_name.strip())


def launch_argv(*, machine_name: str | None) -> list[str]:
    """The flags that hand the facts a launcher was itself given on to a sidecar it starts."""
    return [] if machine_name is None else ["--machine-name", machine_name]
