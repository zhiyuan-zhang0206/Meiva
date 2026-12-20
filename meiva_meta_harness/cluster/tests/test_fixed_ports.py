from __future__ import annotations

from typing import get_type_hints

import pytest

from base.host.env import port_lease
from base.host.env.health_ports import DEFAULT_PORTS
from base.host.env.port_table import FIXED_PORTS
from meiva_meta_harness import cluster
from meiva_meta_harness.cluster import ports as cluster_ports

_PRIVATE_TEST_PORTS_START = 21000


def test_fixed_ports_carry_the_production_values() -> None:
    assert FIXED_PORTS["gateway"] == 8000
    assert FIXED_PORTS["frontend"] == 3000
    assert FIXED_PORTS["app"] == 3001
    assert FIXED_PORTS["postgres"] == 5433
    assert FIXED_PORTS["redis"] == 6380
    assert FIXED_PORTS["pgbouncer"] == 6433


@pytest.mark.parametrize(
    ("slot", "port"), [("gateway_watchdog", 8119), ("agent_runner_watchdog", 8120)]
)
def test_the_watchdog_slots_no_daemon_binds_are_not_in_the_table(slot: str, port: int) -> None:
    assert slot not in FIXED_PORTS
    assert port not in FIXED_PORTS.values()
    assert slot not in get_type_hints(cluster.ClusterPorts)
    assert slot not in DEFAULT_PORTS


def test_fixed_ports_are_unique() -> None:
    holders: dict[int, list[str]] = {}
    for svc, port in FIXED_PORTS.items():
        holders.setdefault(port, []).append(svc)
    collisions = {port: svcs for port, svcs in holders.items() if len(svcs) > 1}
    assert not collisions, f"ports shared by more than one service: {collisions}"


def test_fixed_ports_sit_below_every_source_of_test_ports() -> None:
    assert max(FIXED_PORTS.values()) < _PRIVATE_TEST_PORTS_START


# meiva:note
# The lease band is a population of numbers no other owner may claim: the fixed table is below it.
def test_no_fixed_port_lands_in_the_lease_band() -> None:
    band = range(port_lease.BAND_FIRST, port_lease.BAND_LAST + 1)
    landed = {name: port for name, port in FIXED_PORTS.items() if port in band}
    assert not landed, f"fixed ports inside the lease band: {landed}"


def test_the_recorded_ports_type_names_exactly_the_table() -> None:
    assert set(get_type_hints(cluster.ClusterPorts)) == set(FIXED_PORTS)


def test_a_new_home_records_the_table_as_its_own_copy() -> None:
    ports = cluster_ports.new_home_ports()
    assert ports == FIXED_PORTS
    ports["gateway"] = 1
    assert FIXED_PORTS["gateway"] == 8000
