import json
import os
from ipaddress import ip_address
from pathlib import Path

import pytest
from pydantic import ValidationError

from services.agent_runner.agent_host.invocation.host_runtime.config import (
    PeerConfig,
    read_node_key,
)


def _peer(**overrides: str) -> PeerConfig:
    return PeerConfig.model_validate_json(
        json.dumps(
            {
                "port": 6102,
                "node_key_file": "/node/peer-key",
                "cluster_token_file": "/node/cluster-token",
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


def test_existing_enrolled_key_stays_in_separate_private_custody(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    home = root / "owner"
    home.mkdir()
    custody = root / "enrollment"
    custody.mkdir(mode=0o700)
    key = custody / "node-key.hex"
    _ = key.write_text("42" * 32 + "\n")
    key.chmod(0o600)
    peer = _peer(node_key_home=str(custody), node_key_file=str(key))
    uid = os.geteuid()

    assert (
        read_node_key(peer.node_key_file, home=home, key_home=peer.node_key_home, owner_uid=uid)
        == b"B" * 32
    )
    with pytest.raises(ValueError, match="separate private custody directory"):
        _ = read_node_key(key, home=home, key_home=custody, owner_uid=uid + 1)
    with pytest.raises(ValueError, match="separate private custody directory"):
        _ = read_node_key(custody / "other-secret", home=home, key_home=custody, owner_uid=uid)
    with pytest.raises(ValueError, match="separate private custody directory"):
        _ = read_node_key(key, home=root, key_home=custody, owner_uid=uid)

    key.chmod(0o400)
    with pytest.raises(ValueError, match="configured private mode"):
        _ = read_node_key(key, home=home, key_home=custody, owner_uid=uid)
    key.chmod(0o600)
    custody.chmod(0o750)
    with pytest.raises(ValueError, match="separate private custody directory"):
        _ = read_node_key(key, home=home, key_home=custody, owner_uid=uid)


def test_enrolled_key_path_rejects_symlinked_custody_and_leaf(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    home = root / "owner"
    home.mkdir()
    custody = root / "enrollment"
    custody.mkdir(mode=0o700)
    alias = root / "alias"
    alias.symlink_to(custody, target_is_directory=True)
    substitute = custody / "replacement"
    _ = substitute.write_text("42" * 32)
    substitute.chmod(0o600)
    leaf = custody / "node-key.hex"
    leaf.symlink_to(substitute)

    with pytest.raises(ValueError, match="separate private custody directory"):
        _ = read_node_key(alias / "node-key.hex", home=home, key_home=alias, owner_uid=os.geteuid())
    with pytest.raises(ValueError, match="canonical absolute path"):
        _ = read_node_key(leaf, home=home, key_home=custody, owner_uid=os.geteuid())


def test_peer_config_requires_the_cluster_token_file() -> None:
    raw: dict[str, object] = {"port": 6102, "node_key_file": "/node/peer-key", "endpoints": {}}
    with pytest.raises(ValidationError, match=r"peer\.cluster_token_file is required"):
        _ = PeerConfig.model_validate_json(json.dumps(raw))
