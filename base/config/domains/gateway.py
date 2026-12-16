from __future__ import annotations

from typing import Annotated

from pydantic import Field, JsonValue, field_validator
from pydantic_settings import NoDecode

from base.config.base import EnvSettings
from base.host.net.browser_origins import parse_browser_origins, split_browser_origins

_SCHEDULE_RESTART_METADATA: dict[str, JsonValue] = {
    "capability": "common",
    "restart_required": "schedule",
    "writable": True,
    "sensitive": False,
    "scope": "cluster-pinned",
}


class GatewaySettings(EnvSettings):
    provision_builtin_schedules: bool = Field(
        title="Provision built-in schedules",
        default=True,
        alias="MEIVA_PROVISION_BUILTIN_SCHEDULES",
        description=(
            "Create missing built-in schedules, and resync the script of drifted ones to the "
            "repo template, when the schedule-manager starts. Disable for an unseeded "
            "cluster; existing schedules stay as they are and explicit provisioning still works."
        ),
        json_schema_extra={
            "restart_required": "gateway",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    gateway_client_max_retries: int = Field(
        title="Gateway request retries",
        default=3,
        alias="MEIVA_GATEWAY_MAX_RETRIES",
        description="SDK -> Gateway transient-failure retry count (transport errors + HTTP 429/5xx, idempotent requests only). Gateway cold start is ~0.6s; 3 retries are sufficient.",
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    gateway_client_retry_delay_seconds: float = Field(
        title="Gateway request initial retry delay (seconds)",
        default=1.0,
        alias="MEIVA_GATEWAY_RETRY_DELAY_SECONDS",
        description="SDK -> Gateway HTTP retry base interval (seconds); each retry doubles it (bounded exponential backoff, 8s cap) plus a per-agent jitter offset.",
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    gateway_client_http_timeout_seconds: float = Field(
        title="Gateway request timeout (seconds)",
        default=20.0,
        alias="MEIVA_GATEWAY_HTTP_TIMEOUT_SECONDS",
        description="SDK -> Gateway HTTP connect/read timeout (seconds). Wide margin on purpose: spawn is non-idempotent, so a read timeout on a spawn that DID succeed would let the transport retry re-POST it and orphan a second agent.",
        json_schema_extra={
            "restart_required": "agent",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    gateway_port: int = Field(
        title="Gateway port",
        default=8000,
        alias="MEIVA_GATEWAY_PORT",
        description="uvicorn bind port for the gateway. Override where 8000 is taken; must match the port in MEIVA_GATEWAY_URL / MEIVA_GATEWAY_HEALTH_URL.",
        json_schema_extra={
            "restart_required": "gateway",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": False,
        },
    )

    gateway_url: str = Field(
        title="Gateway URL",
        default="",
        alias="MEIVA_GATEWAY_URL",
        description="Gateway base URL on the cluster's private network. Set on "
        "every unit: an agent-runner reaches the gateway here, and on the gateway "
        "it is this host's own URL.",
        json_schema_extra={
            "restart_required": "ops",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": False,
        },
    )

    browser_origins: Annotated[list[str], NoDecode] = Field(
        title="Frontend browser origins",
        default_factory=list,
        alias="MEIVA_BROWSER_ORIGINS",
        description=(
            "Comma-separated HTTPS origins (https://host[:port]) that each serve the frontend and "
            "the gateway through one reverse proxy (`/api` to the gateway, the rest to Gate). "
            "Only browsers visiting one of these exact origins use same-origin API/SSE; existing "
            "direct frontend URLs retain their gateway-port routing. The first origin is the "
            "primary entry, the one `meiva start` prints in its login link. Requires a frontend "
            "rebuild."
        ),
        json_schema_extra={
            "restart_required": "gateway",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": False,
        },
    )

    @field_validator("browser_origins", mode="before")
    @classmethod
    def _split_browser_origins(cls, value: object) -> object:
        return split_browser_origins(value) if isinstance(value, str) else value

    @field_validator("browser_origins")
    @classmethod
    def _browser_origins(cls, value: list[str]) -> list[str]:
        return list(parse_browser_origins(value))

    grafana_port: int = Field(
        title="Grafana port",
        default=3001,
        alias="MEIVA_GRAFANA_PORT",
        description=(
            "Port of the co-located Grafana instance the gateway reverse-proxies "
            "to when grafana_proxy_enabled is on. Grafana's default HTTP port is "
            "3000; Meiva reserves 3001 so the proxy default matches a Grafana "
            "configured to sit outside the frontend's port."
        ),
        json_schema_extra={
            "restart_required": "gateway",
            "writable": True,
            "sensitive": False,
            "scope": "host",
            "remote_writable": False,
        },
    )
