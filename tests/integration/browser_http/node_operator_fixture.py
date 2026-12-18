import json
from pathlib import Path
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import KEYS, OPERATOR, signed_link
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
    *,
    numberless: UUID | None = None,
) -> tuple[Path, Path]:
    """Two nodes: `air` (no agents) reaches `mini` through `proxy_port`. `mini` runs `AGENT`
    (number 42) and, with `numberless`, one more Agent that has no number."""
    origin_config = configure_node(source, source_port, legacy_aliases=True)
    host_config = configure_node(target, target_port, legacy_aliases=True)
    for home, path, node, peer, endpoints in (
        (source, origin_config, "air", source_peer, {"mini": f"http://127.0.0.1:{proxy_port}"}),
        (target, host_config, "mini", target_peer, {}),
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
        elif numberless is not None:
            config["agents"] = [*_agents(config), _numberless_agent(target, numberless)]
        _ = path.write_text(json.dumps(config), encoding="utf-8")
    return origin_config, host_config


def _agents(config: dict[str, JsonValue]) -> list[JsonValue]:
    agents = config["agents"]
    assert isinstance(agents, list)
    return agents


def _numberless_agent(home: Path, agent: UUID) -> JsonValue:
    workspace = home / "numberless-workspace"
    workspace.mkdir()
    link = signed_link(
        index=0, host="mini", kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR, agent=agent
    )
    return {
        "agent": str(agent),
        "placement": [
            {"payload": link.signing_bytes().decode(), "signature": link.signature.hex()}
        ],
        "workspace": str(workspace),
        "activate": True,
    }
