import pytest

from base.config.domains.daemon.settings import DaemonSettings

# meiva:note
# The settings of the retired delivery-watchdog daemon and of the retired upkeep
# daemons (events-maintenance, TTL reaper) are deleted. A host whose `.env` still sets their
# keys must start: every retired key is inert, not an alias, so the domain neither fails
# validation on it nor carries it as a field.
_RETIRED = {
    "delivery_watchdog_enabled": "MEIVA_DELIVERY_WATCHDOG_ENABLED",
    "delivery_watchdog_interval_seconds": "MEIVA_DELIVERY_WATCHDOG_INTERVAL_SECONDS",
    "delivery_watchdog_threshold_seconds": "MEIVA_DELIVERY_WATCHDOG_THRESHOLD_SECONDS",
    "delivery_watchdog_stale_claimed_idling_threshold_seconds": (
        "MEIVA_DELIVERY_WATCHDOG_STALE_CLAIMED_IDLING_THRESHOLD_SECONDS"
    ),
    "events_maintenance_interval_seconds": "MEIVA_EVENTS_MAINTENANCE_INTERVAL_SECONDS",
    "events_maintenance_pass_deadline_s": "MEIVA_EVENTS_MAINTENANCE_PASS_DEADLINE_S",
    "ttl_reaper_poll_interval_seconds": "MEIVA_TTL_REAPER_POLL_INTERVAL_SECONDS",
    "schedule_fire_log_retention_days": "MEIVA_SCHEDULE_FIRE_LOG_RETENTION_DAYS",
    "schedule_fire_log_cleanup_interval_seconds": "MEIVA_SCHEDULE_FIRE_LOG_CLEANUP_INTERVAL_SECONDS",
}


@pytest.mark.parametrize("field", sorted(_RETIRED))
def test_a_retired_daemon_field_is_gone(field: str) -> None:
    assert field not in DaemonSettings.model_fields


def test_retired_keys_in_a_delivered_environment_are_ignored() -> None:
    # Values a retired field would have rejected (a non-number) prove nothing reads them.
    environment = dict.fromkeys(_RETIRED.values(), "not-a-number")
    environment["MEIVA_HEALTH_PROBE_AGENT_MIN"] = "0"

    daemon = DaemonSettings.from_environment(environment)

    assert daemon.health_probe_agent_min == 0
    assert not set(_RETIRED) & set(daemon.model_dump())
