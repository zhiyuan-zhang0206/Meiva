"""The health daemons' port table: where each one listens by default, and how a config reader overrides it.

Settings-free on purpose (it takes the caller's field reader), so the telemetry alerts, the
daemons' endpoint table (`base.daemon.endpoints`) and the roster all resolve a port the same way.
"""

from __future__ import annotations

from collections.abc import Callable

from base.host.env.port_table import FIXED_PORTS

# Keep the service list here and the port numbers in the fixed port table.
DEFAULT_PORTS: dict[str, int] = {
    name: FIXED_PORTS[name] for name in ("memory_indexer", "agent_host")
}
HEALTH_PORT_OVERRIDES: dict[str, str] = {name: f"{name}_health_port" for name in DEFAULT_PORTS}


def health_port(name: str, *, read_field: Callable[[str], object]) -> int:
    """Resolve a daemon's registered health port through the caller's config reader.

    The caller reads ``<name>_health_port``. A missing override uses the fixed
    port, and an unregistered name raises ``KeyError``.
    """
    override_attr = HEALTH_PORT_OVERRIDES[name]
    override = read_field(override_attr)
    if override is None:
        return DEFAULT_PORTS[name]
    if not isinstance(override, int | str):
        raise TypeError(f"{override_attr} must be a port number, got {type(override).__name__}")
    return int(override)
