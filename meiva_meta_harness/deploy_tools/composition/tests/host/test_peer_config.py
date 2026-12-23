import json
from ipaddress import ip_address

import pytest
from pydantic import ValidationError

from meiva_meta_harness.fleet.config import PeerConfig


def _peer(**overrides: str) -> PeerConfig:
    return PeerConfig.model_validate_json(
        json.dumps(
            {
                "port": 6102,
                "endpoints": {},
                **overrides,
            }
        )
    )


def test_peer_listener_defaults_to_loopback() -> None:
    assert _peer().host == "127.0.0.1"


@pytest.mark.parametrize(
    "config",
    [
        {"host": "192.168.48.4"},
        {"host": "0.0.0.0", "protected_peer_network": "192.168.48.0/24"},  # noqa: S104 — rejected wildcard
        {"host": "192.168.49.4", "protected_peer_network": "192.168.48.0/24"},
        {"host": "8.8.8.8", "protected_peer_network": "8.8.8.0/24"},
    ],
)
def test_peer_listener_rejects_undeclared_and_public_addresses(config: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="Plaintext peer listener must bind"):
        _ = _peer(**config)


def test_peer_network_bounds_plaintext_addresses() -> None:
    peer = _peer(host="192.168.48.4", protected_peer_network="192.168.48.0/24")
    assert peer.admits_plaintext(ip_address("192.168.48.10"))
    assert peer.admits_plaintext(ip_address("127.0.0.1"))
    assert not peer.admits_plaintext(ip_address("192.168.49.10"))
    assert not peer.admits_plaintext(ip_address("224.0.0.1"))


def test_peer_config_rejects_node_key_fields() -> None:
    raw: dict[str, object] = {
        "port": 6102,
        "node_key_file": "/node/peer-key",
        "endpoints": {},
    }
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _ = PeerConfig.model_validate_json(json.dumps(raw))


def test_peer_config_rejects_cluster_token_file() -> None:
    raw: dict[str, object] = {
        "port": 6102,
        "cluster_token_file": "/node/cluster-token",
        "endpoints": {},
    }
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _ = PeerConfig.model_validate_json(json.dumps(raw))


def test_peer_config_accepts_and_validates_single_owner_schedules() -> None:
    raw: dict[str, object] = {
        "port": 6102,
        "endpoints": {},
        "single_owner_schedules": {"memory-arbiter": "main-mini"},
    }
    parsed = PeerConfig.model_validate_json(json.dumps(raw))
    assert parsed.single_owner_schedules == {"memory-arbiter": "main-mini"}

    for bad in (
        {"": "main-mini"},
        {" memory-arbiter": "main-mini"},
        {"memory-arbiter": " main-mini"},
    ):
        with pytest.raises(ValidationError, match="single_owner_schedules"):
            _ = PeerConfig.model_validate_json(
                json.dumps({"port": 6102, "endpoints": {}, "single_owner_schedules": bad})
            )
