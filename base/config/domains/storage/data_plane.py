"""Cluster-plane config — DataPlaneSettings (gateway bearer, events channel, network posture)."""

from __future__ import annotations

import os

from pydantic import Field, field_validator

from base.config.base import EnvSettings


def self_machine_host() -> str:
    """This host's reachable address, mirroring `MachineIdentity.host`
    (env `MEIVA_MACHINE_HOST` > `localhost`). Duplicated at this leaf because
    base.cluster.machine imports settings — a config sub-model cannot import it back."""
    return os.environ.get("MEIVA_MACHINE_HOST", "").strip() or "localhost"


class DataPlaneSettings(EnvSettings):
    data_plane_host: str = Field(
        title="Data plane host address",
        default="",
        alias="MEIVA_DATA_PLANE_HOST",
        description=(
            "Host the per-cluster data-plane URLs are DERIVED with (install "
            "birth / registry-record carry). Empty = loopback (127.0.0.1) — the "
            "single-box posture every cluster uses today. Set it to a reachable "
            "address when the data plane is hosted off-box (external-migration "
            "step of an earlier Task): the born MEIVA_DB_URL / MEIVA_REDIS_URL then carry "
            "that host, and the self-dial loopback rewrite (`_loopback_if_self`) "
            "passes a foreign host through untouched. The URLs, not this knob, "
            "are what every process dials — this field only decides the host "
            "they are born with; the home's start intent records it at birth "
            "(`cli.start_identity`)."
        ),
        json_schema_extra={
            "help_text": "Leave empty to use the loopback address when generating data plane URLs.",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "host",
            "remote_writable": False,
        },
    )

    events_channel: str = Field(
        title="Redis event channel",
        default="meiva:events",
        alias="MEIVA_EVENTS_CHANNEL",
        description="Redis pub/sub channel name for cluster events.",
        json_schema_extra={
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    cluster_secret: str = Field(
        title="Cluster secret",
        default="",
        alias="MEIVA_CLUSTER_SECRET",
        repr=False,
        description=(
            "The gateway's human/control-plane bearer (gateway API, one-time login tickets; never the web login password). "
            "It stays on the gateway: machine callers present their write "
            "generation's API token (an agent or runner process without one fails "
            "instead of presenting this secret), and remote units never receive or "
            "hold this secret (bootstrap does not serve it). Every gateway home has one "
            "(`meiva init` mints it) and the gateway refuses to start without it; the "
            "network reach of the API, /ops and the data plane follows MEIVA_MACHINE_HOST "
            "instead (loopback alone by default). The internal data plane authenticates "
            "whatever the bearer: Postgres/PgBouncer admit only SCRAM write-generation "
            "logins delivered by the launcher, and Redis requires its generated "
            "passwords. Read-only to the config API and CLI: an authenticated caller "
            "(a machine token included) never chooses the human bearer; change it by "
            "editing the gateway .env."
        ),
        json_schema_extra={
            "restart_required": "all",
            "writable": False,
            "sensitive": True,
            "scope": "cluster-pinned",
            "bootstrap": False,
        },
    )

    transport_encryption: str = Field(
        title="Cluster transport encryption mode",
        default="",
        alias="MEIVA_TRANSPORT_ENCRYPTION",
        description=(
            "Declared transport-encryption mode for this cluster's network surface: "
            "tls (TLS terminates in front of the gateway and ops servers), mtls "
            "(mutual TLS), or overlay (an encrypted private overlay network carries "
            "the whole path). Empty is undeclared; a cluster serving off-box "
            "refuses to start until one is declared."
        ),
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    trusted_cidrs: str = Field(
        title="Trusted data plane network ranges (CIDR)",
        default="",
        alias="MEIVA_TRUSTED_CIDRS",
        description=(
            "Comma-separated CIDR ranges, beyond loopback (always trusted), allowed "
            "to reach the data plane (Postgres / Redis). Empty = loopback only. Set "
            "it to the private-network range the agent-runners reach the gateway "
            "from; each range becomes a scram-sha-256 pg_hba host line. The data "
            "plane binds the gateway's own reachable address, not all interfaces."
        ),
        json_schema_extra={
            "help_text": "Leave empty to allow only loopback access; separate network ranges with commas.",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    @field_validator("cluster_secret")
    @classmethod
    def _validate_cluster_secret(cls, v: str) -> str:
        """A non-empty cluster secret must be a URL-safe bearer token.

        It is sent in HTTP authorization headers and written to runner enrollment
        state. Restrict it to the RFC 3986 unreserved set so it is safe to carry
        through those URL-adjacent control-plane surfaces; data-plane passwords
        have independent generation and handling paths.
        """
        allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~-")
        if v and not set(v) <= allowed:
            raise ValueError(
                "MEIVA_CLUSTER_SECRET must be a URL-safe token (letters, digits, and "
                "'._~-') — it is used as a control-plane bearer"
            )
        return v
