# meiva:link cli/fleet_update/docs/structure.md

import shlex
import subprocess
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

from base.deploy.schema.migration_errors import MigrationError
from base.host.db_authority.unit import UnitIdentity
from cli.database.runtime import CommandRuntime

from .forward_readiness import UnitProof
from .forward_unit import PROOF_PREFIX, unit_proof


def _ssh_proof(unit: UnitIdentity, alias: str) -> UnitProof:
    checkout = shlex.quote(f"{unit.home}/source")
    home = shlex.quote(unit.home)
    remote = (
        f"cd {checkout} && MEIVA_HOME={home} MEIVA_CONFIG_FETCH=skip "
        "env -u PYTHONPATH .venv/bin/python -m cli.fleet_update.probes.forward_unit"
    )
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", alias, remote],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    packets = [
        line.removeprefix(PROOF_PREFIX)
        for line in result.stdout.splitlines()
        if line.startswith(PROOF_PREFIX)
    ]
    if result.returncode != 0 or len(packets) != 1:
        raise MigrationError(
            f"{unit.describe()}: no live process proof from SSH alias {alias} "
            f"(exit {result.returncode}, {len(packets)} proof records)"
        )
    proof = UnitProof.model_validate_json(packets[0])
    if proof.unit != unit:
        raise MigrationError(f"{unit.describe()}: SSH answered as {proof.unit.describe()}")
    return proof


def collect_proofs(
    command: CommandRuntime,
    hosts: Mapping[UnitIdentity, str],
) -> list[UnitProof]:
    with ThreadPoolExecutor(max_workers=4) as executor:
        local = executor.submit(unit_proof, command)
        peers = [executor.submit(_ssh_proof, unit, alias) for unit, alias in hosts.items()]
        return [local.result(), *(peer.result() for peer in peers)]
