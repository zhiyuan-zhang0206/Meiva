# meiva:link cli/fleet_update/docs/structure.md

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from base.config import get_field
from base.host.atomic_io import write_bytes_atomic
from base.host.env.boot_policy import MirrorRejectedError
from base.native_process.code_version import CodeVersion, CodeVersionError
from base.native_process.loaded_commit import LoadedCommit
from base.paths.home import resolve_meiva_home
from base.sessions.env_forwarding import managed_service_env
from cli.commands.lifecycle import root_driver
from cli.commands.lifecycle.start import launch_roster, read_launch_inputs
from cli.commands.lifecycle.start.start_config import read_start_config
from cli.database.runtime import CommandRuntime
from services.supervision.roster.service_spec import ServiceSpec

from .config import config_generation
from .readiness import harness_readiness, service_readiness
from .receipt import DomainReceipt, decode_receipt
from .schema import checkpoint_status, guard_stop, schema_snapshot, schema_status, schema_version
from .supervision import process_proof, refresh_expected_launch, stage_expected_launch


class ProbeArgs(argparse.Namespace):
    phase: str
    target: str
    start_budget: int
    launch_repo: Path | None
    require_preflight: bool
    all_services: bool
    only_service: list[str]
    disable_service: list[str]


def _selection(parser: argparse.ArgumentParser) -> None:
    selection = parser.add_mutually_exclusive_group(required=True)
    _ = selection.add_argument("--all-services", action="store_true")
    _ = selection.add_argument("--only-service", action="append", default=[])
    _ = selection.add_argument("--disable-service", action="append", default=[])


def _roster(args: ProbeArgs, command: CommandRuntime) -> tuple[ServiceSpec, ...]:
    return launch_roster(
        command.machine.role(),
        only_services=tuple(args.only_service),
        disabled_services=tuple(args.disable_service),
        all_services=args.all_services,
        machine=command.machine,
        host=command.host,
        home=command.home,
    )


def _selection_key(args: ProbeArgs) -> tuple[str, ...]:
    if args.all_services:
        return ("--all-services",)
    if args.only_service:
        return ("--only-service", *sorted(set(args.only_service)))
    return ("--disable-service", *sorted(set(args.disable_service)))


def _launch_manifest(
    args: ProbeArgs, command: CommandRuntime, roster: tuple[ServiceSpec, ...]
) -> Mapping[str, object]:
    repo = command.checkout if args.launch_repo is None else args.launch_repo.resolve(strict=True)
    inputs = read_launch_inputs(command, read_start_config(command.config))
    env = managed_service_env(inputs.service_path, environ=inputs.environment, venv=repo / ".venv")
    return root_driver.launch_manifest(
        roster, repo, roles=command.machine.role(), env=env, inputs=inputs
    )


def _stage_launch(
    args: ProbeArgs, command: CommandRuntime, target: str, roster: tuple[ServiceSpec, ...]
) -> None:
    stage_expected_launch(
        command.home,
        target=target,
        selection=_selection_key(args),
        manifest=_launch_manifest(args, command, roster),
    )


def _domain(args: ProbeArgs, command: CommandRuntime, target: str, version: int) -> int:
    roles = command.machine.role()
    env = command.config.process_environment()
    stage = args.phase == "prepare"
    pure_runner = "agent-runner" in roles and "gateway" not in roles
    print(f"domain config: target {target}", flush=True)
    generation = config_generation(
        command.config,
        env,
        home=command.home,
        runner=pure_runner,
        stage=stage,
        now=time.time,
        minimum_lifetime=args.start_budget,
        verify_live=not stage,
    )
    print(f"domain schema: target {target}, config {generation}", flush=True)
    db_url = command.config.view.data_plane.db_url
    required, applied, floor = schema_snapshot(db_url, command.checkout / "migrations")
    print(f"domain code floor: target version {version}, database minimum {floor}", flush=True)
    if stage and version < floor:
        return 1
    schema = schema_status(required, applied, allow_pending=stage)
    pending = required - applied if schema == "migration-pending" else set[str]()
    checks = {
        "config": "ready",
        "code-floor": "ready"
        if version >= floor
        else f"target version {version} below minimum {floor}",
        "schema": schema,
        "checkpoint": checkpoint_status(db_url, required, pending=pending),
    }
    if "agent-runner" in roles:
        checks.update(harness_readiness(env, user_home=command.session.user_home))
    roster = _roster(args, command)
    if stage:
        checks.update({spec.session: "selected" for spec in roster if spec.identity_probe})
    else:
        checks.update(service_readiness(roster, target=target))
    receipt = DomainReceipt(
        target,
        "runner" if pure_runner else "local",
        generation,
        schema_version(required),
        schema_version(applied),
        checks,
    )
    expected_path = command.home / "updates" / "fleet-domain-receipt.json"
    if stage:
        _stage_launch(args, command, target, roster)
        expected_path.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(expected_path, receipt.encode().encode(), mode=0o600)
    else:
        _compare_preflight(receipt, expected_path, require_preflight=args.require_preflight)
    print(receipt.line())
    return 0


def _refresh_mirror(args: ProbeArgs, command: CommandRuntime, target: str) -> int:
    roles = command.machine.role()
    pure_runner = "agent-runner" in roles and "gateway" not in roles
    if not pure_runner:
        print(f"domain mirror: target {target}, local config scope")
        return 0
    env = command.config.process_environment()
    generation = config_generation(
        command.config,
        env,
        home=command.home,
        runner=True,
        stage=True,
        now=time.time,
        minimum_lifetime=args.start_budget,
        verify_live=False,
    )
    expected_path = command.home / "updates" / "fleet-domain-receipt.json"
    try:
        prior = decode_receipt(expected_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"domain mirror: target {target}, config {generation}")
        return 0
    if prior.target == target and prior.scope == "runner" and prior.config != generation:
        roster = _roster(args, command)
        outcome = refresh_expected_launch(
            command.home,
            target=target,
            selection=_selection_key(args),
            manifest=_launch_manifest(args, command, roster),
        )
        if outcome == "rejected":
            return 1
        if outcome == "refreshed":
            components = {
                component: state
                for component, state in prior.components.items()
                if state != "selected"
            }
            components.update({spec.session: "selected" for spec in roster if spec.identity_probe})
            updated = DomainReceipt(
                prior.target,
                prior.scope,
                generation,
                prior.schema,
                prior.applied,
                components,
            )
            write_bytes_atomic(expected_path, updated.encode().encode(), mode=0o600)
            print(
                f"domain mirror: target {target}, refreshed config {prior.config} -> {generation}"
            )
            return 0
    print(f"domain mirror: target {target}, config {generation}")
    return 0


def _compare_preflight(
    receipt: DomainReceipt, expected_path: Path, *, require_preflight: bool
) -> None:
    try:
        prior = decode_receipt(expected_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        receipt.components["preflight"] = "missing" if require_preflight else "legacy-unbound"
    else:
        if prior.target != receipt.target:
            receipt.components["preflight"] = f"target SHA changed (staged {prior.target})"
        if (prior.scope, prior.config) != (receipt.scope, receipt.config):
            receipt.components["config"] = f"config generation changed (staged {prior.config})"
        if prior.schema != receipt.schema:
            receipt.components["schema-contract"] = (
                f"target schema version changed (staged {prior.schema})"
            )
        for component, state in prior.components.items():
            if component not in receipt.components:
                receipt.components[component] = "missing readiness check from staged selection"
            elif (
                component.startswith("harness/")
                and state == "ready"
                and receipt.components.get(component) == "not-installed"
            ):
                receipt.components[component] = "was installed during preflight; now absent"


def _stop_guard(command: CommandRuntime, target: str, version: int, read: Callable[[], str]) -> int:
    def hold(minimum: Callable[[], int]) -> None:
        def acknowledge() -> None:
            print(
                f"stop admission: target version {version}, database minimum {minimum()}",
                flush=True,
            )
            print(f"FLEET_STOP_GUARD={target}", flush=True)

        acknowledge()
        for request in iter(read, ""):
            if request != "check\n":
                raise RuntimeError("invalid stop admission request")
            acknowledge()

    try:
        guard_stop(command.config.view.data_plane.db_url, version=version, hold=hold)
    except RuntimeError as exc:
        print(f"stop admission: {exc}", flush=True)
        return 1
    return 0


def main(argv: list[str], *, read: Callable[[], str]) -> int:
    parser = argparse.ArgumentParser()
    _ = parser.add_argument(
        "phase", choices=("prepare", "refresh-mirror", "ready", "stop-guard", "supervision")
    )
    _ = parser.add_argument("target")
    _ = parser.add_argument("--start-budget", type=int, default=0)
    _ = parser.add_argument("--launch-repo", type=Path)
    _ = parser.add_argument("--require-preflight", action="store_true")
    _selection(parser)
    args = parser.parse_args(argv, namespace=ProbeArgs())
    try:
        command = CommandRuntime.create(resolve_meiva_home().resolve())
        image = LoadedCommit.capture(command.checkout)
        actual = image.sha
        if actual is None or actual != args.target:
            print(f"fleet {args.phase}: checkout SHA {actual} differs from target {args.target}")
            return 1
        if args.phase == "supervision":
            return process_proof(
                command.home,
                environ=command.config.process_environment(),
                pid=command.pid,
                target=actual,
                selection=_selection_key(args),
                require_preflight=args.require_preflight,
            )
        _ = get_field("machine_host")
        if args.phase == "refresh-mirror":
            return _refresh_mirror(args, command, actual)
        version = CodeVersion(image).get()
        if args.phase == "stop-guard":
            return _stop_guard(command, actual, version, read)
        return _domain(args, command, actual, version)
    except CodeVersionError as exc:
        print(f"domain code floor: target {args.target}: {exc}")
    except MirrorRejectedError as exc:
        print(f"domain config: target {args.target}: {exc.state} mirror ({exc})")
    except root_driver.RootDriverError as exc:
        print(f"meiva-root: target {args.target}: {exc}")
    except Exception as exc:
        print(f"fleet {args.phase}: target {args.target}: {type(exc).__name__}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], read=sys.stdin.readline))
