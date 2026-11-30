from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Literal

from base.host.boundary.options import options


@dataclass(frozen=True)
class _VisibilityOptions:
    agent_id: int
    agents_cmd: Literal["hide", "unhide"]


@dataclass(frozen=True)
class _ReleaseOptions:
    agent_id: int
    hide: bool
    message: str | None
    source: str | None


def cmd_visibility(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import cmd_agents_visibility
    from cli.database.runtime import runtime_of

    opts = options(args, _VisibilityOptions)
    return cmd_agents_visibility(
        gateway_access_from_boot(runtime_of(args).config),
        opts.agent_id,
        visible=opts.agents_cmd == "unhide",
    )


def cmd_release(args: argparse.Namespace) -> int:
    from base.cluster.machine.boot import gateway_access_from_boot
    from cli.commands.agents.control import cmd_agents_release
    from cli.database.runtime import runtime_of

    opts = options(args, _ReleaseOptions)
    return cmd_agents_release(
        gateway_access_from_boot(runtime_of(args).config),
        opts.agent_id,
        hide=opts.hide,
        message=opts.message,
        source=opts.source,
    )
