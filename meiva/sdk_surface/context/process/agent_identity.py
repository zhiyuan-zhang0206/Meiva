"""Identity derived from the bound or explicitly supplied SDK process context."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

from base.api_contracts.runtime.agent.agent_contract import DEFAULT_HARNESS
from base.api_contracts.runtime.agent.identity import AgentIdentity, parse_agent_uuid
from base.host.env.agent_env import AGENT_ID_ENV, EXTERNAL_TOOL_ENV
from base.paths import agent_workspace_path
from base.paths.home import resolve_meiva_home
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.sdk_surface.context.process.model.identity_plan import (
    caller_facts,
    meiva_harness_refusal,
    self_action_refusal,
)


def _bound(context: MeivaContext | None = None) -> AgentIdentity | None:
    """Read an explicit SDK context or the SDK's process-local entry."""
    context = context if context is not None else process_context.ambient_context()
    return None if context is None else context.identity


# meiva:note
# Whether this process is a script the agent launched rather than the agent's own turn path: the
# bound identity is a real agent's and this process does not own that agent's loop. A process with
# no context (a bare `import meiva`) answers False; a launched script asks this at import time, so
# the read builds its context when the environment carries the agent id.
def is_launched_child() -> bool:
    identity = _bound()
    return bool(
        identity is not None
        and not identity.owns_loop
        and (identity.agent_id is not None or identity.actor is not None)
    )


# meiva:note
# The harness this process runs under, as the bound context names it. When no context is bound, a
# recorded load failure propagates instead of silently falling back to the Meiva Harness name.
def process_harness_name() -> str:
    resolved = process_context.ambient_context()
    if resolved is None:
        from meiva.sdk_surface.context.installation.failure import raise_load_failure

        raise_load_failure()
        return DEFAULT_HARNESS.value
    return resolved.harness.value


def agent_id(context: MeivaContext | None = None) -> UUID | None:
    """Resolve the agent id used to attribute this process's work.

    Returns `None` when no source provides an identity; callers that tolerate
    this pre-bootstrap state must check for it explicitly.
    """
    facts = caller_facts(_bound(context))
    return None if facts is None else facts.agent_id


def local_workspace(context: MeivaContext | None = None) -> Path | None:
    """Resolve a local workspace without a Host capability call."""
    context = context if context is not None else process_context.ambient_context()
    if context is not None:
        return context.agent_workspace() if agent_id(context) is not None else None
    if os.environ.get(EXTERNAL_TOOL_ENV) != "1":
        return None
    raw = os.environ.get(AGENT_ID_ENV)
    return (
        None if raw is None else agent_workspace_path(resolve_meiva_home(), parse_agent_uuid(raw))
    )


def require_agent_id(context: MeivaContext | None = None) -> UUID:
    """Return this process's agent id, or raise if it has none.

    Use this at every call site that stamps the agent id into durable data
    (spawner / message source / etc.) — it fails fast instead of letting
    ``None`` leak into the database as the malformed string ``"agent:None"``.

    Raises:
        RuntimeError: no context carrying an agent id is bound and
        ``MEIVA_AGENT_ID`` is not set in the environment.
    """
    resolved = agent_id(context)
    if resolved is None:
        if context is None:
            from meiva.sdk_surface.context.installation.failure import raise_load_failure

            raise_load_failure()
        raise RuntimeError(
            "this process has no established agent identity — "
            "meiva.agents.spawn / send_message / get_last_message require "
            "a bootstrapped agent process, or MEIVA_AGENT_ID in the environment "
            "of a shell session launched by one"
        )
    return resolved


def assert_self_action(action: str) -> None:
    """Refuse a lifecycle self-action unless this process is a bootstrapped agent
    process — one that both owns the turn loop and has an established identity.

    The identity check fails fast at the source rather than letting an INSERT with
    a null agent_id defer the failure to a DB constraint violation (the case of
    `meiva` imported without a bootstrap, e.g. an ad-hoc `python -c`).

    Raises:
        RuntimeError: this process does not own the agent turn loop (a launched
            background script), or has no established identity.
    """
    harness = process_harness_name()
    meiva_harness_refused = meiva_harness_refusal(harness, action)
    if meiva_harness_refused is not None:
        raise RuntimeError(meiva_harness_refused)
    bound = _bound()
    if bound is None:
        from meiva.sdk_surface.context.installation.failure import raise_load_failure

        raise_load_failure()
    refused = self_action_refusal(caller_facts(bound, harness=harness), action)
    if refused is not None:
        raise RuntimeError(refused)
