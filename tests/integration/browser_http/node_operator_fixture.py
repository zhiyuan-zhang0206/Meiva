import json
from pathlib import Path

from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import KEYS
from tests.integration.browser_http.node_fixture import (
    configure_node,
    write_cluster_token,
)

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def configure_operator_relay(
    source: Path,
    target: Path,
    source_port: int,
    target_port: int,
    source_peer: int,
    target_peer: int,
    proxy_port: int,
) -> tuple[Path, Path]:
    origin_config = configure_node(source, source_port, legacy_aliases=True)
    owner_config = configure_node(target, target_port, legacy_aliases=True)
    for home, path, node, peer, endpoints in (
        (source, origin_config, "air", source_peer, {"mini": f"http://127.0.0.1:{proxy_port}"}),
        (target, owner_config, "mini", target_peer, {}),
    ):
        keyfile = home / "node-key"
        _ = keyfile.write_text(KEYS[node].private_bytes_raw().hex())
        keyfile.chmod(0o600)
        config = _VALUES.validate_json(path.read_bytes())
        config["node"] = node
        config["peer"] = {
            "host": "127.0.0.1",
            "port": peer,
            "node_key_file": str(keyfile),
            "cluster_token_file": str(write_cluster_token(home)),
            "endpoints": dict[str, JsonValue](endpoints),
        }
        if node == "air":
            config["agents"] = []
        _ = path.write_text(json.dumps(config), encoding="utf-8")
    return origin_config, owner_config
