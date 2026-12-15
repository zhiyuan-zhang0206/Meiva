from __future__ import annotations

import json
from pathlib import Path

from base.cluster.dataplane.redis_bridge import RedisBridgeEndpoint, redis_bridge_endpoint
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.paths import meiva_home
from services.supervision.roster.composition import build_services
from services.supervision.roster.gate_plan import BridgeFact, gate_reason


def _remote_data_plane() -> bool:
    return False


def test_redis_bridge_is_retired_from_pg_free_roster() -> None:
    sessions = {service.session for service in build_services(home=meiva_home())}
    assert "redis-bridge" not in sessions


def test_a_macos_gateway_with_a_private_address_is_not_gated(
    unit_home: Path, machine_identity: ConfiguredMachineIdentity
) -> None:
    _ = (unit_home / "start-intent.json").write_text(
        json.dumps(
            {
                "record": {
                    "ports": {"redis": 16380},
                    "gateway_home": str(unit_home),
                    "created_at": "t",
                }
            }
        )
    )
    machine_identity.set(host="10.64.0.7")
    endpoint = redis_bridge_endpoint(
        unit_home,
        machine_host=machine_identity.host,
        remote_data_plane=_remote_data_plane,
        platform="darwin",
    )
    assert endpoint == RedisBridgeEndpoint("10.64.0.7", 16380)
    assert gate_reason("redis-bridge", BridgeFact(unconfigured=None, has_endpoint=True)) is None


def test_a_non_macos_host_is_gated_out(
    unit_home: Path, machine_identity: MachineIdentityReader
) -> None:
    endpoint = redis_bridge_endpoint(
        unit_home,
        machine_host=machine_identity.host,
        remote_data_plane=_remote_data_plane,
        platform="linux",
    )
    assert endpoint is None
    reason = gate_reason("redis-bridge", BridgeFact(unconfigured=None, has_endpoint=False))
    assert reason == "no off-box Redis ingress on this host"
