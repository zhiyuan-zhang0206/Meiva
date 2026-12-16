# meiva:note
# `meiva` host-level observability verbs — `observability` (alias `obs`).
#
# Handlers stay thin and lazy-import their `cmd_*` implementations so building
# the parser never loads Settings.

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Literal

from base.host.boundary.options import options


@dataclass(frozen=True)
class _ObservabilityVerb:
    observability_cmd: Literal["status", "render"]


@dataclass(frozen=True)
class _RenderOptions:
    force: bool
    repo_only: bool


def _h_observability(args: argparse.Namespace) -> int:
    from base.telemetry.lgtm_local import LgtmSettings
    from cli.commands.observability.lgtm import cmd_lgtm_status
    from cli.database import database_factory_of
    from cli.database.runtime import delivered_config, runtime_of

    verb = options(args, _ObservabilityVerb).observability_cmd
    if verb == "render":
        from cli.commands.observability.grafana_render import cmd_grafana_render

        render = options(args, _RenderOptions)
        renderer = runtime_of(args)
        return cmd_grafana_render(
            home=renderer.home,
            force=render.force,
            repo_only=render.repo_only,
            database_factory=database_factory_of(args),
            scratch=renderer.scratch,
        )
    runtime = runtime_of(args)
    return cmd_lgtm_status(
        home=runtime.home,
        repo=runtime.checkout,
        platform=runtime.host.platform,
        machine=runtime.machine,
        observability=LgtmSettings.from_fields(delivered_config(runtime.config).get_field),
    )


def add_observability_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # meiva:note
    # `meiva observability status|render` (short alias `meiva obs`) reads and renders the
    # observability stack of THIS host. The stack itself is installed and started by the
    # agent-host deployer, not by this CLI.
    observability_p = sub.add_parser(
        "observability",
        aliases=["obs"],
        help="observability stack (Loki/Grafana/Tempo/Prometheus) status/render on this "
        "host; `obs` is the short alias",
    )
    observability_sub = observability_p.add_subparsers(dest="observability_cmd", required=True)
    status_p = observability_sub.add_parser("status", help="marker + containers + readiness probes")
    status_p.set_defaults(func=_h_observability)
    render_p = observability_sub.add_parser(
        "render",
        help="render the meiva-ops dashboard from the metric registries and diff it "
        "against this host's provisioning copy (--force writes the render)",
    )
    render_p.add_argument(
        "--force",
        action="store_true",
        help="write the render into this host's provisioning tree (atomic; the "
        "diff preview is the default)",
    )
    render_p.add_argument(
        "--repo-only",
        action="store_true",
        help="skip the installed-plugin registry read — render the checkout's "
        "plugins only (for a preview on a host without a reachable database)",
    )
    render_p.set_defaults(func=_h_observability)
