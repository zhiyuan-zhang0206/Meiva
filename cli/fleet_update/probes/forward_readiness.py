# meiva:link cli/fleet_update/docs/structure.md

from collections.abc import Callable, Iterable
from dataclasses import dataclass

import psycopg
from pydantic import BaseModel, ConfigDict

from base.db.rows import query_all
from base.host.db_authority.unit import UnitIdentity


@dataclass(frozen=True)
class RegisteredUnit:
    machine: str
    home: str | None
    gateway: bool
    runner: bool
    station: bool

    @property
    def roles(self) -> frozenset[str]:
        roles: list[str] = []
        if self.gateway:
            roles.append("gateway")
        if self.runner:
            roles.append("agent-runner")
        if self.station:
            roles.append("observability-station")
        return frozenset(roles)


def registered_units(conn: psycopg.Connection) -> list[RegisteredUnit]:
    return query_all(
        conn,
        RegisteredUnit,
        "SELECT machine_name AS machine, home, serve_gateway AS gateway, "
        "serve_agent_runner AS runner, serve_observability_station AS station "
        "FROM public.machine_units UNION ALL "
        "SELECT name, NULL, false, false, false FROM public.machines m "
        "WHERE NOT EXISTS (SELECT 1 FROM public.machine_units u WHERE u.machine_name = m.name) "
        "ORDER BY machine, home",
    )


class UnitProof(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    unit: UnitIdentity
    roles: list[str]
    checkout: str | None
    writers: dict[str, str | None]


def forward_issues(
    units: Iterable[RegisteredUnit],
    proofs: Iterable[UnitProof],
    *,
    compatible: Callable[[str], bool],
) -> list[str]:
    by_unit: dict[UnitIdentity, UnitProof] = {}
    for proof in proofs:
        if proof.unit in by_unit:
            return [f"{proof.unit.describe()}: duplicate process proof"]
        by_unit[proof.unit] = proof
    issues: list[str] = []
    count = 0
    for unit in units:
        count += 1
        if unit.home is None:
            issues.append(f"{unit.machine}: no registered home")
            continue
        identity = UnitIdentity(machine=unit.machine, home=unit.home)
        label = identity.describe()
        proof = by_unit.pop(identity, None)
        if proof is None:
            issues.append(f"{label}: missing live process proof")
        else:
            issues.extend(_unit_issues(unit, proof, compatible=compatible))
    issues.extend(f"{unit.describe()}: unregistered process proof" for unit in by_unit)
    if not count:
        issues.append("No registered units to certify")
    return issues


def _unit_issues(
    unit: RegisteredUnit, proof: UnitProof, *, compatible: Callable[[str], bool]
) -> list[str]:
    label = proof.unit.describe()
    if not unit.roles or unit.roles != frozenset(proof.roles):
        return [f"{label}: registered and reported capabilities differ"]
    issues: list[str] = []
    if proof.checkout is None or not compatible(proof.checkout):
        issues.append(f"{label}: incompatible applier checkout {proof.checkout}")
    if "meiva-root" not in proof.writers:
        issues.append(f"{label}: missing meiva-root process proof")
    if unit.gateway and "gateway" not in proof.writers:
        issues.append(f"{label}: missing gateway process proof")
    if unit.runner and "ops" not in proof.writers:
        issues.append(f"{label}: missing ops process proof")
    issues.extend(
        f"{label}/{entry}: incompatible running release {sha}"
        for entry, sha in sorted(proof.writers.items())
        if sha is None or not compatible(sha)
    )
    return issues
