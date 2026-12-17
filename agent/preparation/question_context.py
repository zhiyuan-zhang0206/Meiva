# meiva:note
# The agent's open questions for the context it is building, read through the Native host that
# hosts the turn. A context without a Native host (the eval container) or without an agent
# identity has none.
# meiva:link meiva_builtins/plugins/meiva_fleet/docs/ask.md

from __future__ import annotations

from base.agents.context import MeivaContext
from base.agents.questions.model import OpenQuestion


async def read_agent_open_questions(ctx: MeivaContext, agent_id: int | None) -> list[OpenQuestion]:
    if agent_id is None:
        return []
    prompt = ctx.native_host_prompt
    if prompt is None:
        return []
    if ctx.require_identity().agent_id != agent_id:
        raise ValueError("Native host questions belong to a different agent")
    return list(await prompt.open_questions())
