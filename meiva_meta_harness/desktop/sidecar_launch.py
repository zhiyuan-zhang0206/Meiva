# meiva:note
# The launch fact a desktop unit (`browser`, `computer-mcp`) gets from its launcher on the command
# line: the machine the unit serves. `browser` hands it on to its in-unit `browser-mcp` child.
# Every other tunable of these units is a constant in the module that uses it.
#
# meiva:link meiva_meta_harness/desktop/browser/docs/operations.md

from __future__ import annotations

import argparse
from dataclasses import dataclass


@dataclass(frozen=True)
class SidecarLaunch:
    """What the launcher named."""

    name: str


# meiva:note
# Every desktop unit that serves a machine (`browser`, `computer-mcp`) requires the flag, and
# `browser` hands the validated value on to its in-unit `browser-mcp` child.
def add_launch_arguments(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument(
        "--machine-name",
        required=True,
        help="The machine (host.json `node`) this unit serves",
    )


def resolve_launch(*, name: str) -> SidecarLaunch:
    """The launch facts the flags name. Raises ValueError for a blank name."""
    if not name.strip():
        raise ValueError("--machine-name must name the machine this unit serves")
    return SidecarLaunch(name=name.strip())


def launch_argv(*, launch: SidecarLaunch) -> list[str]:
    """The flags that hand the launch name on to the in-unit MCP child."""
    return ["--machine-name", launch.name]
