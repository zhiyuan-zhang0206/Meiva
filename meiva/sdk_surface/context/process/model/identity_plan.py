# meiva:note
# Who is acting, decided over facts the caller read: which agent id a call is attributed to and
# which refusal an agent-only action earns. The facade (`agent_identity.py`) reads the bound
# context and builds the facts; nothing here reads or writes the process.
# meiva:link meiva/docs/sdk-surface/sdk-surface.md

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from base.api_contracts.runtime.agent.agent_contract import DEFAULT_HARNESS, is_built_in
from base.api_contracts.runtime.agent.identity import AgentIdentity


@dataclass(frozen=True, slots=True)
class CallerFacts:
    agent_id: UUID | None
    owns_loop: bool
    harness: str = DEFAULT_HARNESS.value


def caller_facts(
    identity: AgentIdentity | None, *, harness: str = DEFAULT_HARNESS.value
) -> CallerFacts | None:
    if identity is None:
        return None
    return CallerFacts(
        agent_id=identity.agent_id,
        owns_loop=bool(identity.owns_loop),
        harness=harness,
    )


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
