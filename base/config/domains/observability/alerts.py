from __future__ import annotations

from pydantic import Field, SecretStr

from base.config.base import EnvSettings


class AlertsSettings(EnvSettings):
    grafana_admin_password: SecretStr | None = Field(
        title="Grafana administrator password",
        default=None,
        alias="GRAFANA_ADMIN_PASSWORD",
        description=(
            "Admin password for the co-located Grafana API, used for alert silences "
            "and the Grafana admin login."
        ),
        json_schema_extra={
            "restart_required": "all",
            "writable": False,
            "sensitive": True,
            "scope": "host",
            "remote_writable": False,
        },
    )
