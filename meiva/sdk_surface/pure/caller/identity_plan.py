# meiva:note
# Who is acting, decided over facts the caller read: which agent id a call is attributed to,
# which actor string a durable write is stamped with, which refusal an agent-only action earns,
# and the identity an SDK usage event carries. The facade (`agent_identity.py`, the metering
# recorder) reads the bound context, a borrowed lease and the external-caller profile the
# installation carries (parsed once from the process environment by the load) and builds the facts; nothing here reads or writes the process.
# meiva:link meiva/docs/sdk-surface/sdk-surface.md

from __future__ import annotations

from dataclasses import dataclass

from base.agents.context.identity import AgentIdentity
from base.api_contracts.agent_contract import (
    HARNESS_CAPABILITIES,
    Harness,
    HarnessCapabilities,
    harness_capabilities,
)

_UNKNOWN_EXTERNAL_CAPABILITIES = HarnessCapabilities(
    can_fork=False,
    can_compact=False,
    can_attach=False,
    can_restart_while_running=False,
    has_context_meter=False,
    has_run_timeline=False,
)


@dataclass(frozen=True, slots=True)
class CallerFacts:
    agent_id: int | None
    actor: str | None
    owns_loop: bool
    harness: str = "meiva"


@dataclass(frozen=True, slots=True)
class ActorFacts:
    borrowed_agent_id: int | None
    context_supplied: bool
    identity: CallerFacts | None


@dataclass(frozen=True, slots=True)
class ActorDecision:
    actor: str | None
    recheck_load_failure: bool = False


def caller_facts(identity: AgentIdentity | None, *, harness: str = "meiva") -> CallerFacts | None:
    if identity is None:
        return None
    return CallerFacts(
        agent_id=identity.agent_id,
        actor=identity.actor,
        owns_loop=bool(identity.owns_loop),
        harness=harness,
    )


def attributed_agent_id(borrowed_agent_id: int | None, identity: CallerFacts | None) -> int | None:
    if borrowed_agent_id is not None:
        return borrowed_agent_id
    return None if identity is None else identity.agent_id


def actor_before_external(facts: ActorFacts) -> str | None:
    if facts.borrowed_agent_id is not None:
        return f"agent:{facts.borrowed_agent_id}"
    identity = facts.identity
    if facts.context_supplied and identity is not None:
        if identity.actor is not None:
            return identity.actor
        if identity.agent_id is not None:
            return f"agent:{identity.agent_id}"
    return None


def actor_after_external(facts: ActorFacts, external_source: str | None) -> ActorDecision:
    if external_source is not None:
        return ActorDecision(external_source)
    identity = facts.identity
    if identity is not None and identity.actor is not None:
        return ActorDecision(identity.actor)
    if identity is None or identity.agent_id is None:
        return ActorDecision(
            None, recheck_load_failure=identity is None and not facts.context_supplied
        )
    return ActorDecision(f"agent:{identity.agent_id}")


def _caller_capabilities(harness: str) -> HarnessCapabilities:
    if not harness:
        return HARNESS_CAPABILITIES[Harness.MEIVA]
    try:
        return harness_capabilities(harness)
    except ValueError:
        return _UNKNOWN_EXTERNAL_CAPABILITIES


def native_harness_refusal(harness: str, action: str) -> str | None:
    capabilities = _caller_capabilities(harness)
    if action == "attach" and not capabilities.can_attach:
        return (
            f"meiva.self.attach() is only supported on the native 'meiva' harness "
            f"(current harness: {harness!r}); read an image or file with the harness CLI's own "
            f"read tools instead"
        )
    if action == "compact" and not capabilities.can_compact:
        return (
            f"meiva.self.{action}() is only supported on the native 'meiva' harness "
            f"(current harness: {harness!r}); the external harness CLI owns its own "
            f"context window and turn loop"
        )
    return None


def self_action_refusal(identity: CallerFacts | None, action: str) -> str | None:
    if identity is not None:
        refused = native_harness_refusal(identity.harness, action)
        if refused is not None:
            return refused
        if not identity.owns_loop:
            return (
                f"meiva.self.{action}() can only be called from inside an agent process, "
                f"not from a background script launched by one"
            )
    if identity is None or identity.agent_id is None:
        return (
            f"meiva.self.{action}() needs an established agent identity; this process "
            f"never ran the agent bootstrap (agent id is unset)"
        )
    return None
