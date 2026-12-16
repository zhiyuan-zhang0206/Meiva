import json
from pathlib import Path

from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT, CLUSTER, KEYS
from base.cluster.authority.peer_contract.trust import canonical_json
from tests.integration.browser_http.node_fixture import configure_node

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])


def operator_grant(ingress: str, actions: list[str]) -> dict[str, JsonValue]:
    scope = canonical_json(
        {
            "domain": "meiva.operator-peer-grant.v1",
            "cluster": CLUSTER,
            "ingress": ingress,
            "audience": "mini",
            "agent": str(AGENT),
            "generation": 0,
            "actions": actions,
        }
    )
    return {"payload": scope.decode(), "signature": KEYS["operator"].sign(scope).hex()}


def configure_operator_relay(
    source: Path,
    target: Path,
    source_port: int,
    target_port: int,
    source_peer: int,
    target_peer: int,
    proxy_port: int,
    *,
    actions: list[str] | None = None,
) -> tuple[Path, Path]:
    grant = operator_grant("air", ["timeline", "send", "cancel"] if actions is None else actions)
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
            "endpoints": dict[str, JsonValue](endpoints),
        }
        config["operator_peer_grants"] = [grant]
        if node == "air":
            (fixture,) = _ROWS.validate_python(config["agents"])
            config["routes"] = [{"agent": str(AGENT), "placement": fixture["placement"]}]
            config["agents"] = []
        _ = path.write_text(json.dumps(config), encoding="utf-8")
    return origin_config, owner_config
