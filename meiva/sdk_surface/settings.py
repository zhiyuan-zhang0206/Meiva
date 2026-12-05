"""Internal config — the SDK's composition root helpers.

`database()`, `bus()` and `agent_setting()` build what an `meiva.*`
function needs from this process's settings; the connections a process holds live on its bound
`MeivaContext` (`meiva.context.sql` / `.redis` / `.gateway`, `base.agents.context.clients`).

URL source: `base.config.settings` is the single source of truth. An empty SQL URL names no
process resource; the default database factory refuses it before a connection can reach libpq.
"""

import random
from collections.abc import Mapping
from typing import Protocol

from pydantic import BaseModel

from base.agents.context.clients import DatabaseHandle
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock import Clock
from base.config import settings
from base.config.service_read import ConfigAuthority
from base.host.env.agent_slices import ModelOverrides
from meiva.sdk_surface import process_context

from .installation import (
    installed,
)
from .installation import (
    model_catalog as model_catalog,
)
from .installation import (
    provider_keys as provider_keys,
)


# meiva:note
# This process's random generator, for an operation that spreads its retries: the one the bound
# context carries, built once by the root that launched this process (`MeivaContext.require_rng`).
# The installation is not a second place to look -- it holds no generator -- so a process without a
# bound context refuses instead of making one of its own.
def rng() -> random.Random:
    context = process_context.ambient_context()
    if context is None:
        from meiva.sdk_surface import sdk_disable

        sdk_disable.raise_load_failure()
        raise RuntimeError("this process binds no MeivaContext, so it carries no random generator")
    return context.require_rng()


# meiva:note
# An operation's clock: the bound context's, or the installed SDK root's when no context is
# bound. A partial context missing a clock fails explicitly rather than borrowing the root.
def clock() -> Clock:
    context = process_context.ambient_context()
    if context is not None:
        return context.require_clock()
    installation = installed()
    if installation is None or installation.clock is None:
        from meiva.sdk_surface import sdk_disable

        sdk_disable.raise_load_failure()
        raise RuntimeError("the SDK installation carries no Clock")
    return installation.clock


# meiva:note
# The configuration owner this process installed. The installation stores it as an opaque root
# collaborator -- it never reads through it -- so the name of the type, and the refusal a value
# that is not one earns, live here with the code that does read through it.
def config_authority() -> ConfigAuthority:
    installation = installed()
    if installation is None:
        _ = process_context.ambient_context()
        installation = installed()
    carried = None if installation is None else installation.authority
    authority = carried if isinstance(carried, ConfigAuthority) else None
    if authority is None:
        from meiva.sdk_surface import sdk_disable

        sdk_disable.raise_load_failure()
        raise RuntimeError("the SDK installation carries no ConfigAuthority")
    return authority


def model_overrides() -> ModelOverrides:
    """Explicit model tuning of this SDK process, including its delivered pins."""
    from dataclasses import fields

    return ModelOverrides.from_pins(
        {item.name: agent_setting(item.name) for item in fields(ModelOverrides)}
    )


# DB_URL / REDIS_URL / GATEWAY_URL are exposed via module __getattr__ (PEP
# 562) so each access reads the current `settings.X` value rather than a
# load-time snapshot. This removes the conftest "must mutate settings before
# this module is imported" invariant: tests can flip settings.data_plane.db_url at any
# point and the next meiva DB op picks it up.


def __getattr__(name: str) -> str:
    if name == "DB_URL":
        return settings.data_plane.db_url
    if name == "REDIS_URL":
        return settings.data_plane.redis_url
    if name == "GATEWAY_URL":
        from base.cluster.machine import gateway_api_base

        return gateway_api_base(settings.gateway.gateway_url)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# The SDK's composition root: the handles and the agent configuration every `meiva.*` function of
# this process works with. `meiva.*` is a namespace of free functions the agent's code calls inside
# its exec child (or a script one launched), so nothing can pass them a handle; they ask here. The
# exec child's settings carry its agent's overlay (applied at boot), so `agent_setting` reads that
# agent's; a process attached to an agent's native state reads that agent's pins. Nothing is cached: each call builds from the
# settings as they are now. All import lazily — `import meiva` must not pull the psycopg / redis /
# live-events stacks into every exec child (task #3816).


def database() -> DatabaseHandle:
    """A fresh handle from this SDK context's original database owner."""

    return process_context.current_context().clients.database()


class _EventBus(Protocol):
    def publish_best_effort_sync(
        self,
        payload: str,
        *,
        channel: str | None = None,
        decode_responses: bool = True,
        context: str = "",
    ) -> int | None: ...


# meiva:note
# The live event bus of the bound context, which the process root built with its retry jitter drawn
# from the process's random generator. A context that carries none fails explicitly.
def bus() -> _EventBus:
    return process_context.current_context().require_bus()


class _PluginConfigReader(Protocol):
    def config_for(self, name: str, /) -> BaseModel: ...


# meiva:note
# The pins and plugin-config view of the agent this process attached to
# (an external harness attachment: one per process), if any: the lease its context carries.
def attached_agent_view() -> tuple[Mapping[str, object], _PluginConfigReader] | None:
    context = process_context.ambient_context()
    lease = None if context is None or context.identity is None else context.identity.lease
    if lease is None:
        return None
    return lease.config()


def agent_model() -> str:
    """The model bound to this agent run or attached lease."""
    context = process_context.ambient_context()
    attached = attached_agent_view()
    if attached is not None:
        model = attached[0].get("llm_model")
    elif context is not None and context.agent is not None:
        return context.agent.brain.llm_model
    else:
        model = None if context is None else context.exec_model
    if not isinstance(model, str) or not model.strip():
        raise RuntimeError("this process has no configured agent llm_model")
    return model


# meiva:note
# The attached agent's pin, else the settings carrying the exec child's overlay.
def agent_setting(name: str) -> object:
    from base.host.env.agent_slices import agent_setting

    attached = attached_agent_view()
    return agent_setting(
        name,
        attached[0] if attached else None,
        default_reader=lambda _domain, field: config_authority().service_field_value(field),
    )


# meiva:note
# An SDK operation has the delivered/attached setting and the SDK clock, even when its
# partial process context carries no graph AgentSlices. Keep policy assembly at this root.
def timestamp_policy() -> TimestampPolicy:
    enabled = agent_setting("message_timestamps")
    if not isinstance(enabled, bool):
        raise TypeError("message_timestamps must be a boolean")
    return TimestampPolicy.from_clock(clock(), timestamps_enabled=enabled)


# ── Plugin config hierarchical view ──
#
# `meiva.sdk_surface.settings.plugins.<plugin_name>` dynamically resolves the frozen Pydantic
# BaseModel instance for the current turn's agent (bound in by
# the SDK install from the plugin's declared config; an attached agent's overrides by
# `base/packages/plugins/config_view.py`).
#
# Design:
# - SDK implementation module → not in `meiva.help()`, for plugin authors not the agent
# - lazy attribute access → no cache here, so restart / test monkeypatch changes
#   to the registry are immediately visible
# - lazy import SDK installation → avoids settings import triggering an agent
#   module import (test fixture / container mode can still import meiva
#   without connecting agent)


class _PluginsView:
    """`meiva.sdk_surface.settings.plugins` — attribute access routes to the turn's config
    for that plugin (`base/packages/plugins/config_view.py`).

    Plugins not registered raise AttributeError listing known plugin names,
    so typos / "bind hasn't run yet" are immediately visible.
    """

    def __getattr__(self, name: str) -> BaseModel:
        if name.startswith("_"):
            raise AttributeError(name)

        installation = installed()
        configs: Mapping[str, BaseModel] = {} if installation is None else installation.configs
        known = tuple(sorted(configs))
        if name not in known:
            raise AttributeError(
                f"meiva.sdk_surface.settings.plugins.{name} does not exist — plugin {name!r} declares no "
                f"config, or the SDK surface is not installed yet. "
                f"Known plugins: {known or '<empty>'}"
            )
        # The attached agent's overrides over the disk image; otherwise this process's own
        # instance (the exec child's boot applied its agent's overlay to it).
        attached = attached_agent_view()
        return attached[1].config_for(name) if attached else configs[name]


plugins = _PluginsView()
