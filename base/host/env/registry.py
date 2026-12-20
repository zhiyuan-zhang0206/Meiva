"""Derived environment keys and the ambient environment reader for composition roots."""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache

# The Redis ACL runtime password is a file-only data-plane credential.
REDIS_PASSWORD_ENV = "MEIVA_REDIS_PASSWORD"  # noqa: S105 — env key, not a credential

# ── Health ports: service -> env-var alias ──

# The health-port services (one env key each: `MEIVA_<SVC>_HEALTH_PORT`). Adding a daemon with a
# health port = one line here; every consumer (derive_env, daemon.health, start) follows.
_HEALTH_PORT_SERVICES: tuple[str, ...] = (
    "memory_indexer",
    "agent_host",
)


@lru_cache(maxsize=1)
def health_port_env_aliases() -> dict[str, str]:
    """`{service: env-var alias}` for every health-port service — the derive surface."""
    return {svc: f"MEIVA_{svc.upper()}_HEALTH_PORT" for svc in _HEALTH_PORT_SERVICES}


# ── Derived sets (pure functions of the inventory, memoized on first use) ──

_DERIVED_ENV_KEYS = frozenset(
    {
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
    }
)


@lru_cache(maxsize=1)
def derived_env_keys() -> frozenset[str]:
    """The exact set of env-var names `derive_env()` produces."""
    return _DERIVED_ENV_KEYS | frozenset(health_port_env_aliases().values())


# meiva:note
# This process's live environment, read-only: the one door below the config boot for a composition
# root that hands the environment down as a value. A caller that must hand a child a modified view
# of it copies first (`dict(process_environment())`).
# meiva:link base/host/env/docs/registry.md
def process_environment() -> Mapping[str, str]:
    return os.environ
