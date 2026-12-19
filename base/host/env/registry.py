# meiva:note
# The env-key inventory and its child-env projections.
#
# Non-modeled passthrough keys are listed here: display/home/account variables, network proxy
# settings, temporary directories and the TLS bundle. PATH and VIRTUAL_ENV are registered keys
# rebuilt at the delivery site rather than copied blindly. The retired configuration plane no
# longer supplies Settings aliases, so the session-forward allowlist and the health/derive surfaces
# name their keys explicitly.
#
# ``child_env(environ)`` supplies daemon/session environment dicts. Native delivery uses
# ``base.sessions.env_forwarding.forward_env_dict``; secrets never ride argv.
# Current structure: base/host/env/docs/registry.md.

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache

from base.host.env.agent_env import (
    HOST_SCOPE_ENV_KEYS,
)
from base.host.env.agent_env import (
    MEIVA_HOME_ENV as MEIVA_HOME_ENV,
)
from base.host.env.agent_env import (
    SESSION_CREDENTIAL_KEYS as SESSION_CREDENTIAL_KEYS,
)
from base.host.env.processes import (
    NETWORK_PROXY_KEYS as NETWORK_PROXY_KEYS,
)
from base.host.env.processes import (
    OS_PASSTHROUGH_KEYS,
)
from base.host.env.processes import (
    TEMP_DIR_KEYS as TEMP_DIR_KEYS,
)

# The session forward view carries HOME from the parent (a session inherits the account home) in
# addition to the process owner's OS passthrough keys.
HOST_PASSTHROUGH_KEYS = OS_PASSTHROUGH_KEYS | frozenset({"HOME"})

# The Redis ACL runtime password is a file-only data-plane credential.
REDIS_PASSWORD_ENV = "MEIVA_REDIS_PASSWORD"  # noqa: S105 — env key, not a credential

_GUIDE_PASSTHROUGH_KEYS = frozenset(
    {
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
    }
)

_OS_CANONICAL_KEYS = frozenset({"PATH", "VIRTUAL_ENV"})
_TEMP_DIR_KEYS = frozenset(TEMP_DIR_KEYS)

_PASSTHROUGH_KEYS = (
    HOST_PASSTHROUGH_KEYS
    | NETWORK_PROXY_KEYS
    | _GUIDE_PASSTHROUGH_KEYS
    | {REDIS_PASSWORD_ENV}
    | _OS_CANONICAL_KEYS
    | _TEMP_DIR_KEYS
)


# meiva:note
# Whether `environ` names a network proxy (either spelling).
#
# The single reader for `NETWORK_PROXY_KEYS`: `child_env` forwards whichever of
# the keys it finds, and a consumer that has to *decide* whether to leave a
# library's own proxy discovery alone
# asks this instead of re-listing the keys.
def network_proxy_configured(environ: Mapping[str, str]) -> bool:
    return any(environ.get(key) for key in NETWORK_PROXY_KEYS)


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


@lru_cache(maxsize=1)
def session_forward_keys() -> frozenset[str]:
    """The daemon/session child allowlist: the host-scope environment keys plus MEIVA_HOME.

    Cluster-scoped values, agent-scoped knobs and non-modeled MEIVA_* identity (MEIVA_AGENT_ID)
    do not ride a daemon session.
    """
    return HOST_SCOPE_ENV_KEYS | {MEIVA_HOME_ENV}


# meiva:note
# The credentials a session child never receives (an earlier task, 405 ruling 2026-10-30).
#
# `child_env` is the allowlist for daemon-built children; a pty session child is built the other
# way round - it inherits the pty-sessions service's own environment and then takes the caller's
# overlay. That path never consults an allowlist, so the drop has to be its own projection. The
# declaration lives in `base/host/env/agent_env.py` with the other key sets; this function is the
# reader the session backend asks.
def session_credential_keys() -> frozenset[str]:
    return SESSION_CREDENTIAL_KEYS


# ── Projections ──


def _ensure_validated() -> None:
    """A passthrough key cannot also be a session-forward key: two homes for one fact."""
    overlap = _PASSTHROUGH_KEYS & session_forward_keys()
    if overlap:
        raise RuntimeError(
            f"env key(s) {sorted(overlap)!r} are declared both as host-scope and passthrough keys "
            "in base/host/env/registry.py — register each key exactly once"
        )


# meiva:note
# The parent->child env dict a daemon / session child receives, read from `environ`.
#
# POSITIVE allowlist, not a drop list (an earlier Task Phase C, audit F-s3-4): a
# non-modeled knob (MEIVA_AGENT_ID, ...) or agent-scope override never rides a
# daemon session. Host passthroughs (DISPLAY/WAYLAND_DISPLAY/HOME/USER/LOGNAME), the temp-dir
# vars and the machine's network proxy configuration are carried non-empty only — an empty
# $DISPLAY means "no display".
#
# The allow/drop decision is the DATA in this registry; the caller
# (base.sessions.env_forwarding) is the mechanism that applies it.
def child_env(environ: Mapping[str, str]) -> dict[str, str]:
    _ensure_validated()
    env = {k: environ[k] for k in session_forward_keys() if k in environ}
    for key in HOST_PASSTHROUGH_KEYS | _TEMP_DIR_KEYS | NETWORK_PROXY_KEYS:
        if environ.get(key):
            env[key] = environ[key]
    return env


# meiva:note
# This process's live environment, read-only: the one door below the config boot for a composition
# root that hands the environment down as a value. A caller that must hand a child a modified view
# of it copies first (`dict(process_environment())`).
# meiva:link base/host/env/docs/registry.md
def process_environment() -> Mapping[str, str]:
    return os.environ
