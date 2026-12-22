# meiva:note
# Who is acting, decided over facts the caller read: which agent id a call is attributed to,
# which actor string a durable write is stamped with, which refusal an agent-only action earns,
# and the identity an SDK usage event carries. The facade (`agent_identity.py`, the metering
# recorder) reads the bound context and the external-caller profile the installation carries
# (parsed once from the process environment by the load) and builds the facts; nothing here reads
# or writes the process.
# meiva:link meiva/docs/sdk-surface/sdk-surface.md

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from base.api_contracts.agent_contract import DEFAULT_HARNESS, is_built_in
from meiva.support.context.identity import AgentIdentity


@dataclass(frozen=True, slots=True)
class CallerFacts:
    agent_id: UUID | None
    actor: str | None
    owns_loop: bool
    harness: str = DEFAULT_HARNESS.value


@dataclass(frozen=True, slots=True)
class ActorFacts:
    context_supplied: bool
    identity: CallerFacts | None


@dataclass(frozen=True, slots=True)
class ActorDecision:
    actor: str | None
    recheck_load_failure: bool = False


def caller_facts(
    identity: AgentIdentity | None, *, harness: str = DEFAULT_HARNESS.value
) -> CallerFacts | None:
    if identity is None:
        return None
    return CallerFacts(
        agent_id=identity.agent_id,
        actor=identity.actor,
        owns_loop=bool(identity.owns_loop),
        harness=harness,
    )


def actor_before_external(facts: ActorFacts) -> str | None:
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


# meiva:note
# `harness` is None in a tool process of an external harness, which does not know its name.
def meiva_harness_refusal(harness: str | None, action: str) -> str | None:
    if action not in {"attach", "compact"} or is_built_in(harness):
        return None
    current = "an external harness" if harness is None else repr(harness)
    if action == "attach":
        return (
            f"meiva.self.attach() is only supported on the Meiva Harness ('meiva') "
            f"(current harness: {current}); read an image or file with the harness CLI's own "
            f"read tools instead"
        )
    return (
        f"meiva.self.compact() is only supported on the Meiva Harness ('meiva') "
        f"(current harness: {current}): an external harness owns its own context and "
        f"cannot accept a caller-authored summary; use the /compact composer command, which "
        f"calls the harness's own compact() operation"
    )


def self_action_refusal(identity: CallerFacts | None, action: str) -> str | None:
    if identity is not None:
        refused = meiva_harness_refusal(identity.harness, action)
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
