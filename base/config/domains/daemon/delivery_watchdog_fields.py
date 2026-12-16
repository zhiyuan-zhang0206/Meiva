"""The delivery-watchdog enablement flag the service roster still gates on."""

from __future__ import annotations

from pydantic import Field


class DeliveryWatchdogFields:
    """The delivery-watchdog daemon is retired; its interval and threshold fields are gone.

    `delivery_watchdog_enabled` stays because the service roster's flag gate
    (`services/supervision/roster/gate_plan.py`) still reads it.
    """

    delivery_watchdog_enabled: bool = Field(
        title="Enable stalled message monitoring",
        default=True,
        alias="MEIVA_DELIVERY_WATCHDOG_ENABLED",
        description="Run the delivery watchdog daemon on the gateway. On by default; set false to disable stale-pending-inbound alerting cluster-wide.",
        json_schema_extra={
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": True,
        },
    )
