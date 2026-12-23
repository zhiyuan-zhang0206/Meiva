from __future__ import annotations

from base.host.env.port_table import FIXED_PORTS


def test_fixed_ports_are_unique() -> None:
    holders: dict[int, list[str]] = {}
    for svc, port in FIXED_PORTS.items():
        holders.setdefault(port, []).append(svc)
    collisions = {port: svcs for port, svcs in holders.items() if len(svcs) > 1}
    assert not collisions, f"ports shared by more than one service: {collisions}"
