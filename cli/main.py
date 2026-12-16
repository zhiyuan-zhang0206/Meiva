"""`meiva` CLI entry — argparse dispatch to the `cmd_*` implementations in `cli.commands`.

Registered in `pyproject.toml [project.scripts] meiva = "cli.main:entry"`; after
`uv sync`, `.venv/bin/meiva` is callable. Ops layer only, decoupled from the
`meiva.*` SDK — agent should not see cron / infra plumbing.

The argparse tree is composed by `cli.parsers.build_parser`. Settings-free
parser modules own both builders and `_h_*` adapters: agents/notices live
beside their implementations in `cli.commands.agents.parsers`, while the
other domains remain under `cli.parsers`. Each builder binds its own handler
with `set_defaults(func=_h_x)`; dispatch is one `args.func(args)` call. Tests
patch the owning parser module before building the tree, so its binding reads
the patched module global. No command registry or re-export is involved.
Runtime command modules are imported only inside handler bodies. Their
Settings construction can fail on an unconfigured home; main() reports that
failure with an environment template instead of a raw traceback.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from base.host.boundary.options import options
from base.host.env.bootstrap import BootstrapFetchError
from base.native_process.os_platform import ensure_line_buffered_stdio

# Only the settings-free parser composition entry is imported here. Domain
# adapters lazy-import runtime commands when their bound handler is dispatched.
from cli import parsers
from cli.startup.entry_plan import (
    LITE_VERBS,
    normalize_profile_env,
    select_lite_api_token,
    uses_lite_config,
)
from cli.startup.settings_failure import settings_failure_text

if TYPE_CHECKING:
    from base.cluster.machine import MachineIdentityReader
    from cli.database import OpenDatabase, OperatorEventPipeline
    from cli.database.runtime import CommandRuntime

__all__ = [
    "ProducerFactory",
    "deliver_lite_api_token",
    "dispatch_command",
    "dispatch_parsed",
    "entry",
    "main",
    "normalize_process_profile",
    "operator_producer",
    "opt_into_lite_config",
    "parse_command_args",
    "print_settings_load_failure",
    "run_command",
]

# meiva:note
# Builds the command's telemetry producer from its machine identity, home and command runtime (the
# owner the OTLP posture is asked of).
type ProducerFactory = Callable[
    [MachineIdentityReader, Path, CommandRuntime], OperatorEventPipeline
]

_LITE_VERBS = LITE_VERBS


# meiva:note
# Print the env template an unconfigured home's Settings failure needs; the exit status.
def print_settings_load_failure(e: ValidationError) -> int:
    print(settings_failure_text(e), file=sys.stderr)
    return 1


def normalize_process_profile() -> None:
    """Pop the launcher's process profile, recording it for the boot pass.

    The CLI is a settings-full process and must never inherit a launcher-set
    process profile: with no marker, profiles.py constructs every domain as
    before. Importing base.config.profiles initializes base.config first,
    so that constant cannot be used before this cleanup without constructing
    Settings. First start resolves and persists unit identity before importing
    cli.commands; parser construction remains settings-free.

    The popped value is recorded, not discarded: an agent-launched tree keeps
    the launcher's injected runner DB / Redis projections through the authority
    pass only under a live-or-recorded agent profile (base/host/env/dotenv_boot.py
    `_enforce_cluster_env_authority`), so popping without recording made that
    exemption unreachable on every CLI path — `meiva cluster health-probe` run
    from an agent child on a pure agent-runner fell back to the sentinel
    (#4334). The record is never cleared: a nested CLI overwrites it only when
    it carries a fresh live marker of its own.
    """
    normalize_profile_env(os.environ)


# meiva:note
# Verbs that must run without the config fetch build settings-lite instead.
# `base.sessions.env_forwarding` does not forward this var, so processes a
# lite verb spawns never inherit the opt-out.
def opt_into_lite_config(
    args_in: Sequence[str], *, environ: MutableMapping[str, str], home: Path
) -> None:
    if uses_lite_config(args_in):
        environ.setdefault("MEIVA_CONFIG_FETCH", "skip")
        deliver_lite_api_token(environ, home=home)


# meiva:note
# Give an operator's lite CLI the runner token from its installed capability.
#
# Full runner boot consumes the same capability before fetching gateway config.
# Lite verbs skip that boot pass, so they need its API token alone. A launcher
# descendant must keep its delivered authority boundary, even when a token is
# missing; no source leaves the existing bearer behavior in place.
def deliver_lite_api_token(environ: MutableMapping[str, str], *, home: Path) -> None:
    from base.host.env.bootstrap import config_source_is_local, launcher_context
    from base.host.env.dotenv_file import read_env_aliases
    from base.host.net.auth import API_TOKEN_ENV

    resolved = home.resolve()
    local_source = config_source_is_local(environ, env_file=read_env_aliases(resolved / ".env"))
    if (
        select_lite_api_token(
            explicit_bearer=environ.get(API_TOKEN_ENV),
            has_launcher_context=launcher_context(environ) is not None,
            local_config_source=local_source,
            capability_bearer="probe",
        )
        is None
    ):
        return

    from base.host.db_authority.model import AuthorityRefusedError
    from base.host.db_authority.unit import consume_unit

    try:
        capability = consume_unit(resolved)
    except (AuthorityRefusedError, OSError, ValueError):
        return
    token = select_lite_api_token(
        explicit_bearer=environ.get(API_TOKEN_ENV),
        has_launcher_context=launcher_context(environ) is not None,
        local_config_source=local_source,
        capability_bearer=capability.api.token,
    )
    if token is not None:
        environ[API_TOKEN_ENV] = token


# meiva:note
# Parse `args_in` into an `argparse.Namespace`.
def parse_command_args(args_in: list[str]) -> argparse.Namespace:
    return parsers.parse_args(args_in)


def _node_command_args(argv: list[str]) -> argparse.Namespace | None:
    if not argv or argv[0] != "agents":
        return None
    try:
        connection = parsers.node_connection(argv, os.environ, user_home=Path.home())
    except (OSError, ValueError) as exc:
        print(f"meiva agents: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if connection is None:
        return None
    from uuid import uuid4

    node_argv, token = connection
    args = parsers.parse_args(node_argv, node_token_file=token)
    args.node_operation_id = uuid4() if getattr(args, "new_operation", False) else None
    return args


@dataclass(frozen=True)
class _Dispatch:
    func: Callable[[argparse.Namespace], int]


# meiva:note
# Run the handler the parser bound to `args`. A handler whose declared options the namespace does
# not carry (`base.host.boundary.options`) is a parser/handler mismatch, a programming error that raises.
def _invoke(args: argparse.Namespace) -> int:
    return options(args, _Dispatch).func(args)


# meiva:note
# Build the invocation's runtime and bind the clock it just built for this command, so every event
# the command stages is stamped on the same time source as the rest of what it stamps.
def _invocation_runtime(home: Path) -> CommandRuntime:
    from base import telemetry
    from cli.database.runtime import CommandRuntime

    command = CommandRuntime.create(home)
    telemetry.bind_process_clock(command.clock.now)
    return command


# meiva:note
# Execute an already-parsed CLI namespace against an explicit `declared` home.
def dispatch_parsed(
    args: argparse.Namespace,
    *,
    declared: Path,
    producer_factory: ProducerFactory,
    open_database: OpenDatabase,
) -> int:
    home = declared.resolve()
    from base.cluster.machine import MachineRoleInvalid
    from base.paths.private_dir import ensure_private_dir
    from cli.database import operator_database_factory

    # meiva:note
    # The one place the operator's home is created (owner-only, a symlinked home refused); the
    # runtime built next only holds the path.
    ensure_private_dir(declared)
    command = _invocation_runtime(home)
    args.runtime = command
    database_factory = operator_database_factory(
        local_host=command.machine.host,
        home=command.home,
        open_database=open_database,
    )
    args.database_factory = database_factory
    producer = producer_factory(command.machine, command.home, command)
    args.producer = producer
    try:
        return _invoke(args)
    except ValidationError as exc:
        return print_settings_load_failure(exc)
    except (BootstrapFetchError, MachineRoleInvalid) as exc:
        print(f"✗ meiva: {exc}", file=sys.stderr)
        return 1
    finally:
        # meiva:note
        # A quiet verb's first batch can otherwise reach OTLP only in atexit,
        # after concurrent.futures has stopped accepting SDK resource probes.
        # Drain while the interpreter is alive; the emitter still owns shutdown.
        # No pipeline means no work, so settings-free/no-event verbs stay lazy.
        from base import telemetry

        with telemetry.failure_isolated("CLI telemetry drain"):
            telemetry.sync(timeout=5.0)
        producer.close_command(primary=sys.exception())


def main(argv: list[str]) -> int:
    """Run one command with the operator event pipeline as its telemetry producer."""
    node_args = _node_command_args(argv)
    if node_args is not None:
        return _invoke(node_args)

    from cli.database import open_operator_database

    return run_command(
        argv,
        producer_factory=operator_producer,
        open_database=open_operator_database,
    )


def operator_producer(
    machine: MachineIdentityReader,
    home: Path,
    command: CommandRuntime,
) -> OperatorEventPipeline:
    from cli.database import operator_event_pipeline

    return operator_event_pipeline(
        machine=machine,
        home=home,
        # meiva:note
        # The invocation's own clock, the one `CommandRuntime` built for it: the command's events
        # are stamped on the same time source as everything else the command stamps.
        now=command.clock.now,
        otlp_enabled=command.otlp_enabled,
        otlp_endpoint=command.otlp_endpoint,
        rng=command.rng,
    )


# meiva:note
# Run one command, recording this process's job heartbeat as it exits.
#
# A definition the scheduler runs carries `MEIVA_JOB_HEARTBEAT` (the file the run must write) and
# nothing else does, so this is the one place a job command proves it ran: the exit code it
# really reported, from the pid that did the work, written whether it succeeded or failed.
def run_command(
    argv: list[str],
    *,
    producer_factory: ProducerFactory,
    open_database: OpenDatabase,
) -> int:
    from base.host.system.cron.heartbeat_record import recording_exit

    return recording_exit(
        lambda: dispatch_command(
            argv,
            producer_factory=producer_factory,
            open_database=open_database,
        ),
        environ=os.environ,
        pid=os.getpid(),
        clock=lambda: datetime.now(UTC),
    )


# meiva:note
# Run one command; `producer_factory(machine, home, command)` builds its producer and
# `open_database(config, gate, direct_url)` every database handle of the command.
def dispatch_command(
    argv: list[str],
    *,
    producer_factory: ProducerFactory,
    open_database: OpenDatabase,
) -> int:
    # meiva:note
    # Line-buffer stdout so a long command piped into `tee` (every detached rollout / updater
    # session) streams its own progress in real time instead of block-buffering it to the end of
    # the log, out of order against its children's unbuffered output.
    ensure_line_buffered_stdio()
    node_args = _node_command_args(argv)
    if node_args is not None:
        return _invoke(node_args)
    normalize_process_profile()
    # meiva:note
    # The home this command acts on is read here, once, before anything else. `declared` is the
    # path as the environment spells it (a symlinked home is refused when it is created); `home`
    # is the resolved path every later owner (the lite-config opt-in, the command runtime, the
    # producer) is handed.
    from base.paths.home import resolve_meiva_home

    declared = resolve_meiva_home()
    if argv and argv[0] in _LITE_VERBS:
        opt_into_lite_config(argv, environ=os.environ, home=declared)
    args = parse_command_args(argv)
    return dispatch_parsed(
        args,
        declared=declared,
        producer_factory=producer_factory,
        open_database=open_database,
    )


def entry() -> int:
    """Prepare a fresh executable process; embedded callers use main directly."""
    from base.log import prepare_process_logging

    prepare_process_logging()
    return main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(entry())
