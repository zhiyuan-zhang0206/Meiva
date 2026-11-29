# meiva:link cli/fleet_update/docs/structure.md

import sys
from concurrent.futures import ThreadPoolExecutor

from base.config import get_field
from base.deploy.schema.migration_errors import MigrationError
from base.host.db_authority.unit import UnitIdentity
from base.native_process.loaded_commit import LoadedCommit
from base.paths.home import resolve_meiva_home
from cli.commands.lifecycle import root_driver
from cli.database.runtime import CommandRuntime
from services.supervision.roster.composition import build_services, gate_settings
from services.supervision.roster.service_spec import ServiceSpec
from services.supervision.roster.spec import services_for_capabilities_annotated

from .forward_readiness import UnitProof

PROOF_PREFIX = "FORWARD_UNIT="


def _writer_sha(spec: ServiceSpec) -> tuple[str, str | None]:
    if spec.identity_probe is None:
        return spec.session, None
    result = spec.identity_probe()
    return spec.session, result.source_sha if result.alive else None


def _supervised_units(command: CommandRuntime) -> tuple[str | None, set[str]]:
    client = root_driver.root_client(
        command.home, environ=command.config.process_environment(), pid=command.pid
    )
    snapshot = root_driver.root_status(client)
    if snapshot is None:
        raise MigrationError(f"{command.home}: cannot read the live supervisor")
    root = snapshot["root"]
    if root.get("home") != str(command.home):
        raise MigrationError(f"{command.home}: live supervisor home did not match")
    if any("attach" not in row for row in snapshot["units"]):
        raise MigrationError(f"{command.home}: live supervisor omitted service attachment evidence")
    return root.get("source_sha"), {
        row["id"] for row in snapshot["units"] if row.get("attach") == "root"
    }


def _writer_roster(
    command: CommandRuntime, roles: frozenset[str], attached: set[str]
) -> tuple[ServiceSpec, ...]:
    registered = build_services(home=command.home, machine=command.machine, roles=roles)
    declared = {spec.session for spec in registered}
    if unknown := attached - declared:
        raise MigrationError(f"{command.home}: unclassified supervised services {sorted(unknown)}")
    roster = services_for_capabilities_annotated(
        roles,
        settings=gate_settings(),
        machine=command.machine,
        host=command.host,
        services=registered,
        home=command.home,
    )
    selected = {spec.session for spec, reason in roster if reason is None}
    return tuple(
        spec
        for spec in registered
        if (spec.requires_db or spec.db_access is not None) and spec.session in selected | attached
    )


def unit_proof(command: CommandRuntime) -> UnitProof:
    _ = get_field("machine_host")
    roles = command.machine.role()
    source_sha, attached = _supervised_units(command)
    writers = _writer_roster(command, roles, attached)
    with ThreadPoolExecutor(max_workers=4) as executor:
        versions = dict(executor.map(_writer_sha, writers))
    return UnitProof(
        unit=UnitIdentity(machine=command.machine.name(), home=str(command.home)),
        roles=list(roles),
        checkout=LoadedCommit.capture(command.checkout).sha,
        writers={"meiva-root": source_sha, **versions},
    )


def main() -> int:
    command = CommandRuntime.create(resolve_meiva_home().resolve())
    print(PROOF_PREFIX + unit_proof(command).model_dump_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
