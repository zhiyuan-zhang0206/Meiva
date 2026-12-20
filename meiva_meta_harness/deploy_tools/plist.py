"""Prepare's host preflight: render and validate every unit from the typed deploy owner.

`python -m meiva_meta_harness.deploy_tools host preflight --home <H> --out <plist>` runs with the
staged release's own venv and source, so the host, web and sidecar command lines are validated by
the target release's real parsers before activation. It writes the rendered host plist to `--out`
for activation to install; no installed plist's arguments or environment are carried forward.
"""

from __future__ import annotations

import argparse
import os
import plistlib
from collections.abc import Callable
from pathlib import Path

from pydantic import TypeAdapter

from meiva.support.credentials import read_host_credentials
from meiva_meta_harness.agent_host.invocation.host_runtime.__main__ import build_arg_parser
from meiva_meta_harness.agent_host.invocation.host_runtime.config import read_bootstrap_config
from meiva_meta_harness.entrypoints import web_entry
from meiva_meta_harness.host_deploy import host_plist_label as host_plist_label
from meiva_meta_harness.host_deploy import web_plist_label as web_plist_label
from meiva_meta_harness.host_deploy.contracts import resolve_host_config_path
from meiva_meta_harness.host_deploy.fs_ops import write_bytes_atomic
from meiva_meta_harness.host_deploy.plist import (
    SIDECAR_MODULES,
    UnitSpecContext,
    make_unit_context,
    render_unit_content,
    selected_unit_kinds,
    unit_interpreter,
)

__all__ = [
    "host_plist_label",
    "run_host_preflight",
    "web_plist_label",
]


def _require_executable(path: Path, *, what: str) -> None:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"{what} is not an executable file: {path}")


def _validate_interpreters(context: UnitSpecContext, kinds: tuple[str, ...]) -> None:
    deploy = context.deploy
    for kind in kinds:
        interpreter = unit_interpreter(context, kind)
        _require_executable(interpreter, what=f"{kind} unit interpreter")
    if "web" in kinds:
        if deploy.node_bin is not None:
            _require_executable(deploy.node_bin, what="web node binary")
        if deploy.pnpm_bin is not None:
            _require_executable(deploy.pnpm_bin, what="deploy pnpm binary")


_PLIST_OBJECT = TypeAdapter(dict[str, object])
_PLIST_ARGS = TypeAdapter(list[str])


def _program_arguments(raw: bytes) -> list[str]:
    try:
        loaded = _PLIST_OBJECT.validate_python(plistlib.loads(raw))
        args = _PLIST_ARGS.validate_python(loaded.get("ProgramArguments"))
    except (plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(f"Rendered plist has invalid ProgramArguments: {exc}") from None
    return args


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
        from meiva_meta_harness.desktop.browser.daemon import parse_args as parse_browser_args

        _parse_or_fail(kind, lambda: parse_browser_args(args))
    elif kind == "computer-mcp":
        from meiva_meta_harness.desktop.computer.mcp_daemon import parse_args as parse_computer_args

        _parse_or_fail(kind, lambda: parse_computer_args(args))
    elif kind == "pty-sessions":
        from meiva_meta_harness.pty_sessions.daemon import parse_args as parse_pty_args

        _parse_or_fail(kind, lambda: parse_pty_args(args))
    elif kind == "embeddinggemma":
        from meiva_meta_harness.derived.embeddinggemma.config import parse_args as parse_gemma_args

        _parse_or_fail(kind, lambda: parse_gemma_args(args))
    elif kind == "memory-indexer":
        from meiva.support.indexer_launch import parse_explicit_launch

        _parse_or_fail(
            kind,
            lambda: parse_explicit_launch(args, default_home=context.meiva_home, uid=uid),
        )
    elif kind == "memory-search":
        from meiva_meta_harness.derived.memory_search.cli import parse_explicit_config

        _parse_or_fail(
            kind,
            lambda: parse_explicit_config(args, default_home=context.meiva_home),
        )
    else:
        raise ValueError(f"Unknown sidecar kind: {kind}")


def _validate_rendered_unit(kind: str, raw: bytes, context: UnitSpecContext, *, uid: int) -> None:
    argv = _program_arguments(raw)
    if kind == "host":
        _host_parser_check(argv[2:])
    elif kind == "web":
        _web_parser_check(argv[2:])
    elif kind in SIDECAR_MODULES:
        _validate_sidecar(kind, argv, context, uid=uid)
    else:
        raise ValueError(f"Unknown unit kind: {kind}")


def run_host_preflight(
    home: Path,
    out: Path,
    *,
    user_home: Path,
    uid: int,
) -> dict[str, object]:
    """Render and validate the host and every unit spec, then write the host plist to `out`."""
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
    agents_dir = user / "Library" / "LaunchAgents"
    context = make_unit_context(
        host_home=resolved,
        user_home=user,
        config_path=config_path,
        node=config.node,
        deploy=config.deploy,
        agents_dir=agents_dir,
        credentials_file=credentials_file,
        credentials=credentials,
        memory_search_uri=config.memory_search_uri,
    )
    kinds = selected_unit_kinds(context)
    _validate_interpreters(context, kinds)
    rendered: dict[str, bytes] = {}
    for kind in kinds:
        content = render_unit_content(kind, context)
        _validate_rendered_unit(kind, content, context, uid=uid)
        rendered[kind] = content
    host_content = rendered["host"]
    write_bytes_atomic(out, host_content, mode=0o600)
    return {
        "host_plist": {"label": config.deploy.host_label},
        "units": list(kinds),
        "out": str(out),
    }
