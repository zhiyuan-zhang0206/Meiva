"""Authenticated identities for the two model MCP surfaces."""

from dataclasses import dataclass, field
from enum import StrEnum


class Wakeability(StrEnum):
    WAKEABLE = "wakeable"
    PULL_ONLY = "pull-only"


@dataclass(frozen=True, slots=True)
class CloudMcpPrincipal:
    client_id: str
    agent_uuid: str | None
    wakeability: Wakeability


@dataclass(frozen=True, slots=True)
class LocalMcpPrincipal:
    """Any model session on this machine; `caller` names the Agent it claimed."""

    client_id: str = field(default="local_mcp", init=False)
    agent_uuid: None = field(default=None, init=False)


@dataclass(frozen=True, slots=True)
class GatewayMcpPrincipal:
    client_id: str = field(default="gateway_token", init=False)
    agent_uuid: None = field(default=None, init=False)


type SurfacePrincipal = CloudMcpPrincipal | LocalMcpPrincipal | GatewayMcpPrincipal
