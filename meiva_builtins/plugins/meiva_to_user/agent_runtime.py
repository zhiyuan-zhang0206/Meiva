from __future__ import annotations

import asyncio

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from agent.hooks import Hook
from agent.messages import NoteTag, system_note_message
from agent.state import AgentState, PluginStateHandle
from base.agents.context import MeivaContext
from base.agents.to_user import read_document, to_user_limits_from_agent
from base.log import logger
from base.packages.plugins.extensions import PluginContributions
from base.packages.text_budget import count_words
from base.paths import workspace_dir

from ._state import MeivaToUserState
from .preparation import panel_update


def state_handle() -> PluginStateHandle[MeivaToUserState]:
    return PluginStateHandle(MeivaToUserState, "meiva_to_user")


async def _panel_words(ctx: MeivaContext) -> int | None:
    agent = ctx.require_agent()
    if agent.sandbox.eval_isolation or ctx.identity is None:
        return None
    try:
        document = await asyncio.to_thread(
            read_document,
            workspace_dir(ctx.identity.agent_id, home=ctx.require_meiva_home()),
            limits=to_user_limits_from_agent(agent),
        )
    except (OSError, ValueError):
        logger.opt(exception=True).warning(
            "to_user soft limit: the panel could not be read; no reminder"
        )
        return None
    return count_words(document.content or "")


# meiva:link meiva_builtins/plugins/meiva_to_user/docs/meiva_to_user.md
class _ToUserLimitHook(Hook):
    async def __call__(
        self,
        state: AgentState,
        runtime: Runtime[MeivaContext],
        _config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        handle = state_handle()
        recorded = handle.view(state)
        if not recorded.panel_written:
            return None
        ctx = runtime.context
        agent = ctx.require_agent()
        updated, note = panel_update(
            recorded,
            state.compact.version,
            words=await _panel_words(ctx),
            limit=agent.prompt.to_user_soft_limit_words,
            cadence=agent.prompt.to_user_limit_reminder_cadence,
        )
        delta = handle.delta(
            {
                "panel_written": updated.panel_written,
                "reminded": updated.reminded,
                "last_seen_compact": updated.last_seen_compact,
            }
        )
        if note is None:
            return delta
        now = runtime.context.require_clock().now()
        return {
            **delta,
            "messages": [
                system_note_message(
                    content=note,
                    tag=NoteTag.TO_USER_SOFT_LIMIT,
                    picked_up_at=now,
                    created_at=now,
                    inputs=runtime.context.timestamp_policy(),
                )
            ],
        }


to_user_limit_after_exec = _ToUserLimitHook()


def contribute() -> PluginContributions:
    return PluginContributions(
        before_turn=(to_user_limit_after_exec,),
        state=(MeivaToUserState,),
    )
