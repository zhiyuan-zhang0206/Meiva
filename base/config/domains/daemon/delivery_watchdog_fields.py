"""Delivery observation and stale-input retirement settings."""

from __future__ import annotations

from pydantic import Field


class DeliveryWatchdogFields:
    """The delivery-watchdog fields, in their former `daemon.py` order."""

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

    delivery_watchdog_interval_seconds: float = Field(
        title="Stalled message scan interval (seconds)",
        default=30.0,
        alias="MEIVA_DELIVERY_WATCHDOG_INTERVAL_SECONDS",
        description="Interval in seconds for observing stalled inbounds and retiring stale rows. Pending input pickup is owned by the agent host.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    delivery_watchdog_threshold_seconds: float = Field(
        title="Pending message alert threshold (seconds)",
        default=120.0,
        alias="MEIVA_DELIVERY_WATCHDOG_THRESHOLD_SECONDS",
        description="Delivery watchdog stall alert threshold (seconds): a chat inbound still pending longer than this whose owner is idling is reported as a stalled delivery. Baseline 2026-10-22: p50 delivery is 3-5s and 29% of chats exceed 30s, so the old 30s line sat inside normal wake latency; 120s still leaves the 600s-24h tail (the one worth acting on) untouched.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    delivery_watchdog_stale_claimed_idling_threshold_seconds: float = Field(
        title="Idle agent message cleanup threshold (seconds)",
        default=7200.0,
        alias="MEIVA_DELIVERY_WATCHDOG_STALE_CLAIMED_IDLING_THRESHOLD_SECONDS",
        description="Stale-claimed dead-letter threshold for IDLING owners (seconds): a 'claimed' chat inbound whose owner is idling and whose claim is older than this is flipped to 'done'. Hosted agents stay idling without booting, so their claims never hit the reconcile path; running owners are never swept.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )
