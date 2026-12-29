"""Internal config — the SDK's composition root helpers.

`agent_setting()` reads what an `meiva.*` function needs from this process's settings; the
clients a process holds live on its bound `MeivaContext` (`meiva.support.context.clients`).
"""

import random
from typing import Protocol, runtime_checkable

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock import Clock
from base.host.env.agent_slices import ModelOverrides
from meiva.sdk_surface.context.installation.state import (
    installed,
)
from meiva.sdk_surface.context.installation.state import (
    model_catalog as model_catalog,
)
from meiva.sdk_surface.context.installation.state import (
    provider_keys as provider_keys,
)
from meiva.sdk_surface.context.process import process_context


# meiva:note
# This process's random generator, for an operation that spreads its retries: the one the bound
# context carries, built once by the root that launched this process (`MeivaContext.require_rng`).
# The installation is not a second place to look -- it holds no generator -- so a process without a
# bound context refuses instead of making one of its own.
def rng() -> random.Random:
    context = process_context.ambient_context()
    if context is None:
        from meiva.sdk_surface.context.installation.failure import raise_load_failure

        raise_load_failure()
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
        from meiva.sdk_surface.context.installation.failure import raise_load_failure

        raise_load_failure()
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
    from meiva.sdk_surface.context.installation.failure import raise_load_failure

    raise_load_failure()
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
# agent's. Nothing is cached: each call builds from the settings as they are now. All import
# lazily — `import meiva` must not pull the settings and LM stacks into every exec
# child.


def agent_model() -> str:
    """The model bound to this agent run."""
    context = process_context.ambient_context()
    if context is not None and context.agent is not None:
        return context.agent.brain.llm_model
    model = None if context is None else context.exec_model
    if not isinstance(model, str) or not model.strip():
        raise RuntimeError("this process has no configured agent llm_model")
    return model


# meiva:note
# The settings carrying the exec child's overlay, else the installation's defaults.
def agent_setting(name: str) -> object:
    from base.host.env.agent_slices import agent_setting

    return agent_setting(
        name,
        default_reader=lambda _domain, field: _installed_settings().service_field_value(field),
    )


# meiva:note
# An SDK operation has the delivered setting and the SDK clock, even when its
# partial process context carries no graph AgentSlices. Keep policy assembly at this root.
def timestamp_policy() -> TimestampPolicy:
    enabled = agent_setting("message_timestamps")
    if not isinstance(enabled, bool):
        raise TypeError("message_timestamps must be a boolean")
    return TimestampPolicy.from_clock(clock(), timestamps_enabled=enabled)
