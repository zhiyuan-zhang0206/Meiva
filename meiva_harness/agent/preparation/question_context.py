# meiva:note
# The agent's open questions for the context it is building, read through the Meiva Harness host that
# hosts the turn. A context without a Meiva Harness host (the eval container) or without an agent
# identity has none.
# meiva:link meiva_builtins/features/fleet/docs/ask.md

from __future__ import annotations

from uuid import UUID

from base.api_contracts.harness.values import OpenQuestion
from meiva_harness.context.turn.run import HarnessContext


async def read_agent_open_questions(
    ctx: HarnessContext, agent_id: UUID | None
) -> list[OpenQuestion]:
    if agent_id is None:
        return []
    prompt = ctx.meiva_harness_host_prompt
    if prompt is None:
        return []
    if ctx.require_identity().agent_id != agent_id:
        raise ValueError("Meiva Harness host questions belong to a different agent")
    return list(await prompt.open_questions())
