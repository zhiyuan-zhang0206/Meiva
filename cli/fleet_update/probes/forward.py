# meiva:link cli/fleet_update/docs/structure.md

import argparse
import re
import subprocess
import sys
from functools import cache

import psycopg

from base.db.code_version_gate import read_minimum_code_version
from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS, ForwardMigration, forward_by_name
from base.deploy.schema.migration_errors import MigrationError
from base.deploy.schema.migrations import apply_forward_migration, check_forward_schema
from base.host.db_authority.unit import UnitIdentity
from base.native_process.code_version import first_parent_count, has_release_ancestor
from base.native_process.loaded_commit import LoadedCommit
from base.paths.home import resolve_meiva_home
from cli.commands.data_plane.config import data_plane_config_from_boot
from cli.commands.lifecycle.start.migrations import (
    forward_migration_authority,
    forward_pooler_clients,
    migration_connection,
)
from cli.database import open_operator_database, operator_database_factory
from cli.database.runtime import CommandRuntime

from .forward_hosts import collect_proofs
from .forward_readiness import forward_issues, registered_units


class ForwardArgs(argparse.Namespace):
    action: str
    name: str
    ssh_unit: list[list[str]]


def _require_fleet(
    conn: psycopg.Connection,
    command: CommandRuntime,
    marker: ForwardMigration,
    *,
    loaded_sha: str,
    hosts: dict[UnitIdentity, str],
) -> tuple[int, int]:
    release = marker.compatible_release
    if release is None:
        raise MigrationError(f"No compatible release pinned for {marker.name}")
    minimum = first_parent_count(command.checkout, release)
    floor = read_minimum_code_version(conn)

    @cache
    def compatible(sha: str) -> bool:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return False
        return has_release_ancestor(command.checkout, release, sha) and first_parent_count(
            command.checkout, sha
        ) >= max(minimum, floor)

    if not compatible(loaded_sha):
        raise MigrationError(f"Operator release {loaded_sha} is incompatible with {release}")
    units = registered_units(conn)
    registered = {(unit.machine, unit.home) for unit in units}
    for unit in hosts:
        if (unit.machine, unit.home) not in registered:
            raise MigrationError(f"{unit.describe()}: no matching unit registration")
    proofs = collect_proofs(command, hosts)
    if units != registered_units(conn):
        raise MigrationError("Forward migration registration changed during live observation")
    if issues := forward_issues(units, proofs, compatible=compatible):
        raise MigrationError("; ".join(issues))
    print(
        f"{marker.name}: {len(units)} compatible registered units, "
        f"cluster minimum {floor}, required {minimum}"
    )
    return floor, minimum


def _ssh_units(raw: list[list[str]]) -> dict[UnitIdentity, str]:
    hosts: dict[UnitIdentity, str] = {}
    for machine, home, alias in raw:
        unit = UnitIdentity(machine=machine, home=home)
        if unit in hosts or not alias or alias.startswith("-"):
            raise MigrationError(f"{unit.describe()}: invalid or duplicate SSH unit binding")
        hosts[unit] = alias
    return hosts


def _parse_args(argv: list[str]) -> ForwardArgs:
    parser = argparse.ArgumentParser(description="Check or apply a reviewed forward migration")
    _ = parser.add_argument("action", choices=("check", "apply"))
    _ = parser.add_argument("name")
    _ = parser.add_argument(
        "--ssh-unit",
        action="append",
        nargs=3,
        default=[],
        metavar=("MACHINE", "HOME", "SSH_ALIAS"),
        help="Run the live writer proof on a registered home other than the operator's",
    )
    return parser.parse_args(argv, namespace=ForwardArgs())


def _run(args: ForwardArgs, command: CommandRuntime, marker: ForwardMigration) -> None:
    hosts = _ssh_units(args.ssh_unit)
    loaded_sha = LoadedCommit.capture(command.checkout).sha
    if loaded_sha is None:
        raise MigrationError("Cannot identify the operator's loaded release")
    directory = command.checkout / "migrations"
    config = data_plane_config_from_boot(command.config)
    if args.action == "check":
        factory = operator_database_factory(
            local_host=command.machine.host, home=command.home, open_database=open_operator_database
        )
        with migration_connection(database_factory=factory, config=config, home=command.home) as (
            conn,
            _,
        ):
            _ = check_forward_schema(conn, marker, migrations_dir=directory)
            _ = _require_fleet(conn, command, marker, loaded_sha=loaded_sha, hosts=hosts)
        return

    authority = forward_migration_authority(config=config, home=command.home)
    with authority.session(autocommit=True) as conn:
        apply_forward_migration(
            conn,
            name=marker.name,
            machine_name=command.machine.name,
            migrations_dir=directory,
            home=command.home,
            authority=authority,
            require_fleet=lambda entry: _require_fleet(
                conn, command, entry, loaded_sha=loaded_sha, hosts=hosts
            ),
            pooler_clients=lambda: forward_pooler_clients(config=config, home=command.home),
        )
    print(f"{marker.name}: applied marker and schema contract verified")


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    try:
        marker = forward_by_name(FORWARD_MIGRATIONS).get(args.name)
        if marker is None:
            raise MigrationError(f"No reviewed forward migration named {args.name}")
        command = CommandRuntime.create(resolve_meiva_home().resolve())
        _run(args, command, marker)
    except (
        MigrationError,
        psycopg.Error,
        subprocess.SubprocessError,
        RuntimeError,
        OSError,
        ValueError,
    ) as exc:
        print(f"Forward migration refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
