# meiva:note
# The environment keys derived by the configuration registry.

from __future__ import annotations

import os


def test_derived_keys_are_the_derive_env_surface() -> None:
    from base.host.env.registry import derived_env_keys, health_port_env_aliases

    expected = {
        "MEIVA_CLUSTER_SECRET",
        "MEIVA_GATEWAY_PORT",
        "MEIVA_GATEWAY_URL",
        "MEIVA_GATEWAY_HEALTH_URL",
        "MEIVA_FRONTEND_HEALTHCHECK_URL",
        "MEIVA_APP_PORT",
        "MEIVA_MEMORY_SEARCH_PORT",
        "MEIVA_MEMORY_SEARCH_URI",
        "MEIVA_BROWSER_CDP_PORT",
        "MEIVA_PERMISSIONS_HELPER_PORT",
    } | set(health_port_env_aliases().values())
    assert derived_env_keys() == expected


def test_health_port_aliases_follow_the_env_key_shape() -> None:
    from base.host.env.registry import health_port_env_aliases

    aliases = health_port_env_aliases()
    assert set(aliases) == {"memory_indexer", "agent_host"}
    for svc, alias in aliases.items():
        assert alias == f"MEIVA_{svc.upper()}_HEALTH_PORT"


def test_process_environment_is_the_live_process_environment() -> None:
    from base.host.env.registry import process_environment

    assert process_environment() is os.environ
