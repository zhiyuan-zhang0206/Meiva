"""Enrollment and peer listener configuration from the Host bootstrap."""

import json
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from pathlib import Path
from typing import Self

from pydantic import Field, ValidationError, model_validator

from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    NodeConfig,
    Port,
    StrictJSON,
    read_host_json,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_json import host_json_document


class PeerConfig(StrictJSON):
    host: str = "127.0.0.1"
    port: Port
    endpoints: dict[str, str]
    protected_peer_network: IPv4Network | IPv6Network | None = None
    preferred_probe_hosts: tuple[str, ...] = ()
    single_owner_schedules: dict[str, str] = Field(default_factory=dict)

    def admits_plaintext(self, address: IPv4Address | IPv6Address) -> bool:
        network = self.protected_peer_network
        return address.is_loopback or (
            network is not None
            and address in network
            and not (address.is_global or address.is_multicast or address.is_unspecified)
        )

    @model_validator(mode="after")
    def validate_bind(self) -> Self:
        if not self.admits_plaintext(ip_address(self.host)):
            raise ValueError(
                "Plaintext peer listener must bind to loopback or its protected peer network"
            )
        if any(not host or not host.strip() for host in self.preferred_probe_hosts):
            raise ValueError("peer.preferred_probe_hosts must contain only non-empty host names")
        if len(set(self.preferred_probe_hosts)) != len(self.preferred_probe_hosts):
            raise ValueError("peer.preferred_probe_hosts must not contain duplicate host names")
        for schedule_name, owner_host in self.single_owner_schedules.items():
            if not schedule_name or schedule_name.strip() != schedule_name:
                raise ValueError(
                    "peer.single_owner_schedules keys must be non-empty trimmed schedule names"
                )
            if not owner_host or owner_host.strip() != owner_host:
                raise ValueError(
                    "peer.single_owner_schedules values must be non-empty trimmed host names"
                )
        return self


class FleetBootstrap(NodeConfig):
    peer: PeerConfig | None = None

    @model_validator(mode="after")
    def validate_peer_port(self) -> Self:
        if self.peer is not None and self.peer.port == self.port:
            raise ValueError("local and peer listeners must have distinct ports")
        if self.deploy is not None:
            if self.deploy.root_port == self.port:
                raise ValueError("deploy.root_port must be distinct from local port")
            if self.peer is not None and self.deploy.root_port == self.peer.port:
                raise ValueError("deploy.root_port must be distinct from peer.port")
        return self

    def local(self) -> NodeConfig:
        return NodeConfig.model_validate(self.model_dump(exclude={"peer"}, exclude_unset=True))


def read_fleet_bootstrap(path: Path, *, home: Path) -> FleetBootstrap:
    raw = read_host_json(path, home=home)
    try:
        return FleetBootstrap.model_validate_json(json.dumps(host_json_document(raw, home=home)))
    except ValidationError as error:
        error.add_note(f"in {path}")
        raise
