from __future__ import annotations

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime

from base.agents.to_user.limits import to_user_limits_from_agent
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import FeatureContributions
from meiva.support.to_user.panel_io import read_panel_words
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.messages import NoteTag, system_note_message
from meiva_harness.agent.state import AgentState, PluginStateHandle
from meiva_harness.features.to_user._state import MeivaToUserState
from meiva_harness.features.to_user.preparation import panel_update


def state_handle() -> PluginStateHandle[MeivaToUserState]:
    return PluginStateHandle(MeivaToUserState, "meiva_to_user")


async def _panel_words(ctx: MeivaContext) -> int | None:
    agent = ctx.require_agent()
    agent_id = None if ctx.identity is None else ctx.identity.agent_id
    if agent_id is None:
        return None
    return await read_panel_words(
        agent_id,
        home=ctx.require_meiva_home(),
        limits=to_user_limits_from_agent(agent),
    )


# meiva:link meiva_builtins/features/to_user/docs/meiva_to_user.md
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


def contribute() -> FeatureContributions:
    return FeatureContributions(
        before_turn=(to_user_limit_after_exec,),
        state=(MeivaToUserState,),
    )
