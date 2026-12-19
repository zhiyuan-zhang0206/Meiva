# meiva:note
# The env-key inventory and its child-env projections.

from __future__ import annotations

import os


def test_session_forward_carries_host_scope_keys_and_home() -> None:
    from base.host.env.registry import HOST_SCOPE_ENV_KEYS, MEIVA_HOME_ENV, session_forward_keys

    expected = frozenset(HOST_SCOPE_ENV_KEYS) | {MEIVA_HOME_ENV}
    assert session_forward_keys() == expected
    assert "MEIVA_AGENT_ID" not in session_forward_keys()
    assert {"MEIVA_GATEWAY_URL", "MEIVA_GATEWAY_PORT"} <= session_forward_keys()


def test_session_forward_carries_the_ambient_passthroughs() -> None:
    from base.host.env.registry import HOST_PASSTHROUGH_KEYS

    assert (
        frozenset({"DISPLAY", "WAYLAND_DISPLAY", "HOME", "USER", "LOGNAME"})
        == HOST_PASSTHROUGH_KEYS
    )


def test_child_env_carries_the_login_identity() -> None:
    from base.host.env.registry import child_env

    env = child_env({"USER": "operator", "LOGNAME": "operator"})
    assert env["USER"] == "operator"
    assert env["LOGNAME"] == "operator"


def test_child_env_carries_the_machine_network_proxy_configuration() -> None:
    from base.host.env.registry import NETWORK_PROXY_KEYS, child_env, network_proxy_configured

    assert {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    } == NETWORK_PROXY_KEYS
    direct: dict[str, str] = {}
    proxied = {
        "HTTPS_PROXY": "http://127.0.0.1:7897",
        "no_proxy": "localhost,127.0.0.1",
        "ALL_PROXY": "",
    }
    assert not (NETWORK_PROXY_KEYS & set(child_env(direct)))
    assert network_proxy_configured(proxied) is True
    assert network_proxy_configured(direct) is False
    env = child_env(proxied)
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7897"
    assert env["no_proxy"] == "localhost,127.0.0.1"
    assert "ALL_PROXY" not in env


def test_the_cluster_secret_rides_no_forwarded_view() -> None:
    from base.host.env.registry import child_env, session_forward_keys

    launcher = {"MEIVA_CLUSTER_SECRET": "human-bearer"}
    assert "MEIVA_CLUSTER_SECRET" not in session_forward_keys()
    assert "MEIVA_CLUSTER_SECRET" not in child_env(launcher)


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


def test_child_env_accepts_the_registry_projection() -> None:
    from base.host.env.registry import child_env

    assert child_env({}) == {}


def test_process_environment_is_the_live_process_environment() -> None:
    from base.host.env.registry import process_environment

    assert process_environment() is os.environ
