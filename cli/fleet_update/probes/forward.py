# meiva:link cli/fleet_update/docs/structure.md

import argparse
import json
import re
import subprocess
import sys
from functools import cache

import httpx
import psycopg
from psycopg.rows import tuple_row

from base.cluster.machine.boot import gateway_access_from_boot
from base.db.code_version_gate import read_minimum_code_version
from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS, ForwardMigration, forward_by_name
from base.deploy.schema.migration_errors import MigrationError
from base.deploy.schema.migrations import apply_forward_migration, check_forward_schema
from base.native_process.code_version import first_parent_count
from base.native_process.loaded_commit import LoadedCommit
from base.paths.home import resolve_meiva_home
from cli.commands.data_plane.config import data_plane_config_from_boot
from cli.commands.lifecycle.start.migrations import migration_connection
from cli.commands.management.fleet_gateway import read_roster
from cli.database import open_operator_database, operator_database_factory
from cli.database.runtime import CommandRuntime

from ..plan.roster import parse_roster
from .forward_readiness import forward_issues


class ForwardArgs(argparse.Namespace):
    action: str
    name: str


def _require_fleet(
    conn: psycopg.Connection,
    command: CommandRuntime,
    marker: ForwardMigration,
    *,
    loaded_sha: str,
    applying: bool,
) -> None:
    release = marker.compatible_release
    if release is None:
        raise MigrationError(f"No compatible release pinned for {marker.name}")
    minimum = first_parent_count(command.checkout, release)
    floor = read_minimum_code_version(conn)

    @cache
    def compatible(sha: str) -> bool:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return False
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", release, sha],
            cwd=command.checkout,
            capture_output=True,
            check=False,
            timeout=10,
        )
        return result.returncode == 0 and first_parent_count(command.checkout, sha) >= max(
            minimum, floor
        )

    if not compatible(loaded_sha):
        raise MigrationError(f"Operator release {loaded_sha} is incompatible with {release}")
    with conn.cursor(row_factory=tuple_row) as cur:
        units = cur.execute(
            "SELECT machine_name FROM machine_units UNION SELECT name FROM machines"
        )
        expected: set[str] = {row[0] for row in units}
    rows = parse_roster(json.dumps(read_roster(gateway_access_from_boot(command.config))))
    if issues := forward_issues(rows, expected, compatible=compatible):
        raise MigrationError("; ".join(issues))
    if applying and floor < minimum:
        raise MigrationError(f"Cluster minimum {floor} must reach {minimum} before apply")
    print(
        f"{marker.name}: {len(rows)} compatible machines, cluster minimum {floor}, required {minimum}"
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Check or apply a reviewed forward migration")
    _ = parser.add_argument("action", choices=("check", "apply"))
    _ = parser.add_argument("name")
    args = parser.parse_args(argv, namespace=ForwardArgs())
    try:
        marker = forward_by_name(FORWARD_MIGRATIONS).get(args.name)
        if marker is None:
            raise MigrationError(f"No reviewed forward migration named {args.name}")
        command = CommandRuntime.create(resolve_meiva_home().resolve())
        image = LoadedCommit.capture(command.checkout)
        loaded_sha = image.sha
        if loaded_sha is None:
            raise MigrationError("Cannot identify the operator's loaded release")
        directory = command.checkout / "migrations"
        config = data_plane_config_from_boot(command.config)
        factory = operator_database_factory(
            local_host=command.machine.host, home=command.home, open_database=open_operator_database
        )
        with migration_connection(database_factory=factory, config=config, home=command.home) as (
            conn,
            _,
        ):
            if args.action == "check":
                _ = check_forward_schema(conn, marker, migrations_dir=directory)
                _require_fleet(conn, command, marker, loaded_sha=loaded_sha, applying=False)
            else:
                apply_forward_migration(
                    conn,
                    name=marker.name,
                    machine_name=command.machine.name,
                    migrations_dir=directory,
                    home=command.home,
                    require_fleet=lambda entry: _require_fleet(
                        conn, command, entry, loaded_sha=loaded_sha, applying=True
                    ),
                )
                print(f"{marker.name}: applied marker and schema contract verified")
    except (
        MigrationError,
        httpx.HTTPError,
        psycopg.Error,
        RuntimeError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"Forward migration refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
