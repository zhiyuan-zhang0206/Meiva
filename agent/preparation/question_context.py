# meiva:note
# The agent's open questions for the context it is building, read through the Native owner that
# hosts the turn. A context without a Native owner (the eval container) or without an agent
# identity has none.
# meiva:link meiva_builtins/plugins/meiva_fleet/docs/ask.md

from __future__ import annotations

from base.agents.context import MeivaContext
from base.agents.questions.model import OpenQuestion


async def read_agent_open_questions(ctx: MeivaContext, agent_id: int | None) -> list[OpenQuestion]:
    if agent_id is None:
        return []
    owner = ctx.native_owner_prompt
    if owner is None:
        return []
    if ctx.require_identity().agent_id != agent_id:
        raise ValueError("Native owner questions belong to a different agent")
    return list(await owner.open_questions())
