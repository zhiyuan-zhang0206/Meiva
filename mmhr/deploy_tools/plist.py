"""The services this release runs on a host, made from `host.json` and checked.

`python -m mmhr.deploy_tools host preflight --home <H> --out <file>` runs with the
release's own interpreter and code, so every command line is one that its real parsers accept.
Nothing is carried forward from an installed plist, and nothing is installed here
(`host_deploy.host_units`).
"""

from __future__ import annotations

import argparse
import os
import plistlib
from collections.abc import Callable
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from pydantic import TypeAdapter

from base.host.system.launchd import launcher_prefix_length
from meiva.support.credentials import read_host_credentials
from mmhr.agent_host.invocation.host_runtime.config import read_bootstrap_config
from mmhr.agent_host.invocation.host_runtime.serve.launch_args import build_arg_parser
from mmhr.desktop.permissions_helper.lifecycle import permissions_launcher_for_deploy
from mmhr.entrypoints import web_entry
from mmhr.host_deploy import web_plist_label as web_plist_label
from mmhr.host_deploy.contracts import resolve_host_config_path
from mmhr.host_deploy.host_units import HostUnits, RenderedUnit
from mmhr.host_deploy.plist import (
    SIDECAR_MODULES,
    UnitSpecContext,
    make_unit_context,
    render_unit_content,
    selected_unit_kinds,
    unit_interpreter,
    unit_label,
)

__all__ = [
    "run_host_preflight",
    "validate_rendered_unit",
    "web_plist_label",
]


def _require_executable(path: Path, *, what: str) -> None:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"{what} is not an executable file: {path}")


def _validate_interpreters(context: UnitSpecContext, kind: str) -> None:
    _require_executable(unit_interpreter(context, kind), what=f"{kind} unit interpreter")
    if kind == "web" and context.deploy.node_bin is not None:
        _require_executable(context.deploy.node_bin, what="web node binary")


# The stdlib-only scripts every unit runs.
_LAUNCHERS = ("node_entry.py", "web_entry.py")
_PLIST_OBJECT = TypeAdapter(dict[str, object])
_PLIST_ARGS = TypeAdapter(list[str])


def _program_arguments(raw: bytes) -> list[str]:
    try:
        loaded = _PLIST_OBJECT.validate_python(plistlib.loads(raw))
        args = _PLIST_ARGS.validate_python(loaded.get("ProgramArguments"), strict=True)
    except (plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(f"Rendered plist has invalid ProgramArguments: {exc}") from None
    payload = args[launcher_prefix_length(args) :]
    if not payload:
        raise ValueError("Rendered plist ProgramArguments must contain an executable")
    return payload


def _parse_or_fail(kind: str, parse: Callable[[], object]) -> None:
    try:
        _ = parse()
    except (SystemExit, argparse.ArgumentError, ValueError, TypeError) as exc:
        raise ValueError(f"{kind} unit arguments rejected by the daemon parser: {exc}") from None


def _host_parser_check(argv: list[str]) -> None:
    parser = build_arg_parser(exit_on_error=False)
    _parse_or_fail("host", lambda: parser.parse_args(argv))


def _web_parser_check(argv: list[str]) -> None:
    parser = web_entry.build_parser()
    parser.exit_on_error = False
    _parse_or_fail("web", lambda: parser.parse_args(argv))


def _sidecar_arguments(argv: list[str], kind: str) -> list[str]:
    try:
        separator = argv.index("--")
    except ValueError:
        raise ValueError(f"{kind} unit arguments have no '--' separator") from None
    return argv[separator + 1 :]


def _validate_sidecar(kind: str, argv: list[str], context: UnitSpecContext, *, uid: int) -> None:
    args = _sidecar_arguments(argv, kind)
    if kind == "browser":
        from mmhr.desktop.browser.daemon import parse_args as parse_browser_args

        _parse_or_fail(kind, lambda: parse_browser_args(args))
    elif kind == "computer-mcp":
        from mmhr.desktop.computer.mcp_daemon import parse_args as parse_computer_args

        _parse_or_fail(kind, lambda: parse_computer_args(args))
    elif kind == "mcp-daemon":
        if args:
            raise ValueError(f"mcp-daemon unit takes no arguments, got {args}")
    elif kind == "pty-sessions":
        from mmhr.pty_sessions.daemon import parse_args as parse_pty_args

        _parse_or_fail(kind, lambda: parse_pty_args(args))
    elif kind == "memory-indexer":
        from mmhr.derived.memory_indexer.cli import parse_explicit_launch

        _parse_or_fail(
            kind,
            lambda: parse_explicit_launch(args, default_home=context.meiva_home, uid=uid),
        )
    elif kind == "memory-search":
        from mmhr.derived.memory_search.cli import parse_explicit_config

        _parse_or_fail(
            kind,
            lambda: parse_explicit_config(args, default_home=context.meiva_home),
        )
    else:
        raise ValueError(f"Unknown sidecar kind: {kind}")


def validate_rendered_unit(kind: str, raw: bytes, context: UnitSpecContext, *, uid: int) -> None:
    """Check the service payload against its daemon parser."""
    argv = _program_arguments(raw)
    if kind == "host":
        _host_parser_check(argv[2:])
    elif kind == "web":
        _web_parser_check(argv[2:])
    elif kind in SIDECAR_MODULES:
        _validate_sidecar(kind, argv, context, uid=uid)
    else:
        raise ValueError(f"Unknown unit kind: {kind}")


def _render(kind: str, context: UnitSpecContext, *, uid: int) -> RenderedUnit:
    _validate_interpreters(context, kind)
    content = render_unit_content(kind, context)
    validate_rendered_unit(kind, content, context, uid=uid)
    return RenderedUnit(kind=kind, label=unit_label(kind, context), plist=content.decode())


def run_host_preflight(home: Path, *, user_home: Path, uid: int, platform: str) -> HostUnits:
    """Make and check the unit of every service. A Host that could not run raises; what is wrong
    with another service is in the result."""
    resolved = home.resolve()
    user = user_home.resolve()
    config_path = resolve_host_config_path(resolved).resolve()
    config = read_bootstrap_config(config_path, home=resolved)
    if config.deploy is None:
        raise ValueError(f"{resolved} host.json has no deploy section")
    if config.credentials_file is not None and config.credentials_file.is_absolute():
        raise ValueError("host.json credentials_file must stay relative to the host home")
    credentials = read_host_credentials(resolved, config.credentials_file, uid=uid)
    credentials_file = (
        None if config.credentials_file is None else (resolved / config.credentials_file).resolve()
    )
    context = make_unit_context(
        host_home=resolved,
        user_home=user,
        config_path=config_path,
        node=config.node,
        deploy=config.deploy,
        agents_dir=user / "Library" / "LaunchAgents",
        credentials_file=credentials_file,
        credentials=credentials,
        memory_search_uri=config.memory_search_uri,
    )
    context = replace(
        context,
        permissions_launcher=permissions_launcher_for_deploy(
            context.meiva_home, user_home=user, platform=platform
        ),
    )
    units: list[RenderedUnit] = []
    problems: dict[str, str] = {}
    for kind in selected_unit_kinds(context):
        try:
            units.append(_render(kind, context, uid=uid))
        except (ValueError, TypeError) as error:
            if kind == "host":
                raise
            problems[kind] = str(error)
    scripts = files("mmhr.entrypoints")
    launchers = {name: scripts.joinpath(name).read_text("utf-8") for name in _LAUNCHERS}
    return HostUnits(units=tuple(units), launchers=launchers, problems=problems)
