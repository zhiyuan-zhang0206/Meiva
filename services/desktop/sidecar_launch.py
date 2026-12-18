# meiva:note
# The launch facts a desktop MCP sidecar (`browser-mcp`, `computer-mcp`) gets from its launcher on
# the command line: the machine the unit serves and the OTLP collector its events go to. Every
# other tunable of these sidecars is a constant in the module that uses it.
# meiva:link services/desktop/browser/docs/operations.md

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass

from base.telemetry.host_telemetry import DEFAULT_OTEL_ENDPOINT

# meiva:note
# Expand step: a launchd unit rendered before these flags existed names the same facts in its
# `EnvironmentVariables`. A flag wins; the variable is read only when the flag is absent. Both
# readers go once every host's units carry the flags.
_LEGACY_MACHINE_NAME_ENV = "MEIVA_MACHINE_NAME"
_LEGACY_OTLP_ENDPOINT_ENV = "MEIVA_TELEMETRY_OTLP_ENDPOINT"


@dataclass(frozen=True)
class SidecarLaunch:
    """What the launcher named. `machine_name` is "" when it named none (no machine identity);
    `otlp_endpoint_explicit` is whether it named the collector rather than leaving the default."""

    machine_name: str
    otlp_endpoint: str
    otlp_endpoint_explicit: bool


def add_launch_arguments(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument(
        "--machine-name", default=None, help="The machine (host.json `node`) this unit serves"
    )
    _ = parser.add_argument(
        "--otlp-endpoint",
        default=None,
        help=f"OTLP/HTTP collector for this unit's events (default {DEFAULT_OTEL_ENDPOINT})",
    )


def resolve_launch(
    *, machine_name: str | None, otlp_endpoint: str | None, environ: Mapping[str, str]
) -> SidecarLaunch:
    """The launch facts from the flags, else from a pre-flag unit's environment.

    Raises ValueError for an endpoint that is not an http(s) URL."""
    name = machine_name if machine_name is not None else environ.get(_LEGACY_MACHINE_NAME_ENV, "")
    endpoint = (
        otlp_endpoint if otlp_endpoint is not None else environ.get(_LEGACY_OTLP_ENDPOINT_ENV)
    )
    if endpoint is not None and not endpoint.strip().startswith(("http://", "https://")):
        raise ValueError(f"--otlp-endpoint must be an http(s) URL, got {endpoint!r}")
    return SidecarLaunch(
        machine_name=name.strip(),
        otlp_endpoint=DEFAULT_OTEL_ENDPOINT if endpoint is None else endpoint.strip(),
        otlp_endpoint_explicit=endpoint is not None,
    )


def launch_argv(*, machine_name: str | None, otlp_endpoint: str | None) -> list[str]:
    """The flags that hand the facts a launcher was itself given on to a sidecar it starts."""
    argv: list[str] = []
    if machine_name is not None:
        argv += ["--machine-name", machine_name]
    if otlp_endpoint is not None:
        argv += ["--otlp-endpoint", otlp_endpoint]
    return argv
