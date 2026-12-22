from pathlib import Path
from uuid import UUID

from pydantic import JsonValue, TypeAdapter

from tests.integration.browser_http.node_fixture import (
    configure_node,
    read_node_document,
    save_node_config,
)

_VALUES: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def configure_user_relay(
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
    (alias 42) and, with `numberless`, one more hidden Agent, which gets no alias."""
    origin_config = configure_node(source, source_port, numbered=True)
    host_config = configure_node(target, target_port, numbered=True)
    for home, path, node, peer, endpoints in (
        (source, origin_config, "air", source_peer, {"mini": f"http://127.0.0.1:{proxy_port}"}),
        (target, host_config, "mini", target_peer, {"air": f"http://127.0.0.1:{source_peer}"}),
    ):
        config = read_node_document(home, path)
        config["node"] = node
        config["peer"] = {
            "host": "127.0.0.1",
            "port": peer,
            "endpoints": dict[str, JsonValue](endpoints),
        }
        if node == "air":
            config["agents"] = []
        elif numberless is not None:
            agents = config["agents"]
            assert isinstance(agents, list)
            config["agents"] = [*agents, _numberless_agent(target, numberless)]
        save_node_config(home, path, config)
    return origin_config, host_config


def _numberless_agent(home: Path, agent: UUID) -> JsonValue:
    workspace = home / "numberless-workspace"
    workspace.mkdir()
    return {
        "agent": str(agent),
        "host_node": "mini",
        "workspace": str(workspace),
        "activate": True,
        "display_to_user": False,
    }
