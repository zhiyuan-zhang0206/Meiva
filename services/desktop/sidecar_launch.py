# meiva:note
# The launch facts a desktop MCP sidecar (`browser-mcp`, `computer-mcp`) gets from its launcher on
# the command line: the machine the unit serves and the OTLP collector its events go to. Every
# other tunable of these sidecars is a constant in the module that uses it.
# meiva:link services/desktop/browser/docs/operations.md

from __future__ import annotations

import argparse
from dataclasses import dataclass

from base.telemetry.host_telemetry import DEFAULT_OTEL_ENDPOINT


@dataclass(frozen=True)
class SidecarLaunch:
    """What the launcher named. `otlp_endpoint_explicit` is whether it named the collector rather
    than leaving the default."""

    machine_name: str
    otlp_endpoint: str
    otlp_endpoint_explicit: bool


# meiva:note
# `required` is for a sidecar that serves a machine (`browser-mcp`, `computer-mcp`); the browser
# unit only hands the flags on to its in-unit `browser-mcp` and takes them optionally.
def add_launch_arguments(parser: argparse.ArgumentParser, *, required: bool) -> None:
    _ = parser.add_argument(
        "--machine-name",
        required=required,
        default=None,
        help="The machine (host.json `node`) this unit serves",
    )
    _ = parser.add_argument(
        "--otlp-endpoint",
        default=None,
        help=f"OTLP/HTTP collector for this unit's events (default {DEFAULT_OTEL_ENDPOINT})",
    )


def resolve_launch(*, machine_name: str, otlp_endpoint: str | None) -> SidecarLaunch:
    """The launch facts the flags name.

    Raises ValueError for a blank machine name or an endpoint that is not an http(s) URL."""
    if not machine_name.strip():
        raise ValueError("--machine-name must name the machine this unit serves")
    if otlp_endpoint is not None and not otlp_endpoint.strip().startswith(("http://", "https://")):
        raise ValueError(f"--otlp-endpoint must be an http(s) URL, got {otlp_endpoint!r}")
    return SidecarLaunch(
        machine_name=machine_name.strip(),
        otlp_endpoint=DEFAULT_OTEL_ENDPOINT if otlp_endpoint is None else otlp_endpoint.strip(),
        otlp_endpoint_explicit=otlp_endpoint is not None,
    )


def launch_argv(*, machine_name: str | None, otlp_endpoint: str | None) -> list[str]:
    """The flags that hand the facts a launcher was itself given on to a sidecar it starts."""
    argv: list[str] = []
    if machine_name is not None:
        argv += ["--machine-name", machine_name]
    if otlp_endpoint is not None:
        argv += ["--otlp-endpoint", otlp_endpoint]
    return argv
