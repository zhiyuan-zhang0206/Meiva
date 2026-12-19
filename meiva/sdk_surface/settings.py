"""Internal config — the SDK's composition root helpers.

`database()` and `agent_setting()` build what an `meiva.*`
function needs from this process's settings; the connections a process holds live on its bound
`MeivaContext` (`base.agents.context.clients`). The SDK boot hands that context no database or
Redis client of its own: `database()` answers only the factory a root handed its clients.

"""

import random
from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock import Clock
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
# What an SDK installation reads agent settings through: by field name, with no default. The exec
# child carries the settings its launch delivered; every other SDK process carries the code
# defaults (`meiva.boot.default_fields`). The installation stores it as an opaque root
# collaborator, so the refusal of a value that is not one lives here with the code that reads it.
@runtime_checkable
class FieldReader(Protocol):
    def service_field_value(self, name: str) -> object: ...


def _installed_settings() -> FieldReader:
    installation = installed()
    if installation is None:
        _ = process_context.ambient_context()
        installation = installed()
    carried = None if installation is None else installation.authority
    if isinstance(carried, FieldReader):
        return carried
    from meiva.sdk_surface import sdk_disable

    sdk_disable.raise_load_failure()
    raise RuntimeError("the SDK installation carries no settings owner")


def model_overrides() -> ModelOverrides:
    """Explicit model tuning of this SDK process, including its delivered pins."""
    from dataclasses import fields

    return ModelOverrides.from_pins(
        {item.name: agent_setting(item.name) for item in fields(ModelOverrides)}
    )


# The SDK's composition root: the handles and the agent configuration every `meiva.*` function of
# this process works with. `meiva.*` is a namespace of free functions the agent's code calls inside
# its exec child (or a script one launched), so nothing can pass them a handle; they ask here. The
# exec child's settings carry its agent's overlay (applied at boot), so `agent_setting` reads that
# agent's; a process attached to an agent's Meiva Harness state reads that agent's pins. Nothing is cached: each call builds from the
# settings as they are now. All import lazily — `import meiva` must not pull the psycopg / redis /
# live-events stacks into every exec child (task #3816).


# meiva:note
# The pins of the agent this process attached to (an external harness attachment: one per
# process), if any: the lease its context carries.
def attached_agent_pins() -> Mapping[str, object] | None:
    context = process_context.ambient_context()
    lease = None if context is None or context.identity is None else context.identity.lease
    if lease is None:
        return None
    return lease.config()


def agent_model() -> str:
    """The model bound to this agent run or attached lease."""
    context = process_context.ambient_context()
    attached = attached_agent_pins()
    if attached is not None:
        model = attached.get("llm_model")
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

    attached = attached_agent_pins()
    return agent_setting(
        name,
        attached,
        default_reader=lambda _domain, field: _installed_settings().service_field_value(field),
    )


# meiva:note
# An SDK operation has the delivered/attached setting and the SDK clock, even when its
# partial process context carries no graph AgentSlices. Keep policy assembly at this root.
def timestamp_policy() -> TimestampPolicy:
    enabled = agent_setting("message_timestamps")
    if not isinstance(enabled, bool):
        raise TypeError("message_timestamps must be a boolean")
    return TimestampPolicy.from_clock(clock(), timestamps_enabled=enabled)
