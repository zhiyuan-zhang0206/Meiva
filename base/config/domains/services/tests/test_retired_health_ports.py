import pytest

from base.config.domains.services.settings import ServiceSettings

# meiva:note
# The /healthz port fields of the retired daemons (labeler, heartbeat, delivery-watchdog,
# events-maintenance, pg-backup, TTL reaper, schedule-manager) are deleted. A home born before
# the deletion still has their `MEIVA_<NAME>_HEALTH_PORT` keys in its `.env` (birth wrote one per
# slot of the fixed port table), so every retired key is inert: the domain neither fails
# validation on it nor carries it as a field.
_RETIRED = {
    "labeler_health_port": "MEIVA_LABELER_HEALTH_PORT",
    "heartbeat_health_port": "MEIVA_HEARTBEAT_HEALTH_PORT",
    "delivery_watchdog_health_port": "MEIVA_DELIVERY_WATCHDOG_HEALTH_PORT",
    "events_maintenance_health_port": "MEIVA_EVENTS_MAINTENANCE_HEALTH_PORT",
    "pg_backup_health_port": "MEIVA_PG_BACKUP_HEALTH_PORT",
    "ttl_reaper_health_port": "MEIVA_TTL_REAPER_HEALTH_PORT",
    "schedule_manager_health_port": "MEIVA_SCHEDULE_MANAGER_HEALTH_PORT",
}


@pytest.mark.parametrize("field", sorted(_RETIRED))
def test_a_retired_daemon_health_port_field_is_gone(field: str) -> None:
    assert field not in ServiceSettings.model_fields


def test_retired_health_port_keys_in_a_delivered_environment_are_ignored() -> None:
    # Values a port field would have rejected (a non-number) prove nothing reads them.
    environment = dict.fromkeys(_RETIRED.values(), "not-a-port")
    environment["MEIVA_AGENT_HOST_HEALTH_PORT"] = "18114"

    services = ServiceSettings.from_environment(environment)

    assert services.agent_host_health_port == 18114
    assert not set(_RETIRED) & set(services.model_dump())
