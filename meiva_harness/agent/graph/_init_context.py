# meiva:link meiva_harness/agent/graph/docs/context-notes/context-notes.md

from __future__ import annotations

from langchain_core.messages import BaseMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import Command

from base.agents.prompt.question_render import reinjection_text
from base.agents.prompt.skill_selection import indexed_skill_identifiers
from base.log import logger
from meiva.support.context import MeivaContext, agent_id_from_config
from meiva_harness.agent import state as _state
from meiva_harness.agent.messages import NoteTag, harness_note_message
from meiva_harness.agent.nodes import INIT_CONTEXT, NodeName
from meiva_harness.agent.preparation.question_context import read_agent_open_questions
from meiva_harness.agent.state import CapabilitiesState, ContextReset
from meiva_harness.input_composer.message import opening_note_message
from meiva_harness.input_composer.prompt.context_notes import context_notes
from meiva_harness.input_composer.prompt.live import skill_view
from meiva_harness.input_composer.prompt.system_prompt import build_system_prompt
from meiva_harness.input_composer.startup import project_skills_note
from meiva_harness.lm.catalog import require_model_catalog

from ._shared import require_meiva_harness
from .hooks.cwd import ValidateCwdAfterInitHook
from .node_log import StallConfig, node_lifecycle


async def _open_questions_note(
    ctx: MeivaContext, agent_id: int, reset: ContextReset
) -> list[BaseMessage]:
    if not reset.tail:
        return []
    text = reinjection_text(
        await read_agent_open_questions(ctx, agent_id),
        source="read from your host state, not from your summary",
    )
    if not text:
        return []
    now = ctx.require_clock().now()
    return [
        harness_note_message(
            content=text,
            tag=NoteTag.CONTEXT,
            picked_up_at=now,
            created_at=now,
            inputs=ctx.timestamp_policy(),
        )
    ]


async def init_context_node(
    state: _state.AgentState,
    runtime: Runtime[MeivaContext],
    config: RunnableConfig,
) -> Command[NodeName]:
    ctx = runtime.context
    require_meiva_harness(ctx.harness)
    standing = ctx.builds_standing_context()
    async with node_lifecycle(
        INIT_CONTEXT,
        messages=state.messages,
        agent_id=agent_id_from_config(config),
        turn_progress=runtime.context.turn_progress,
        stall=StallConfig(runtime.context.require_agent().read("agent", "node_stall_dump_seconds")),
        meiva_harness_turn=runtime.context.meiva_harness_turn,
        context_version=state.compact.version,
    ):
        cwd_update = await ValidateCwdAfterInitHook()(state, runtime, config)
        reset = state.context_reset
        if state.messages:
            # History intact — nothing to establish. A parked tail here would
            # mean a requester cleared the history and something re-populated it
            # before this node ran; drop it rather than splicing it into the
            # middle of a live conversation.
            if reset.tail:
                logger.warning(
                    "[init-context] messages non-empty ({}) with a parked tail of {} — "
                    "dropping the tail",
                    len(state.messages),
                    len(reset.tail),
                )
                return Command[NodeName](
                    update={**(cwd_update or {}), "context_reset": ContextReset()},
                    goto=reset.resume,
                )
            return Command[NodeName](
                update=cwd_update or None,
                goto=reset.resume,
            )

        # Record what `# Capabilities` covers BEFORE rendering it. The section is
        # frozen into the SystemMessage below while `meiva.skills` stays an uncached
        # live scan, so this snapshot is the only thing that can later tell the
        # two apart — see `meiva_harness/agent/graph/hooks/capabilities.py`. Taken first on purpose:
        # a skill landing between the two calls is then rendered but not
        # recorded, so the drift check names it one extra time, where the reverse
        # order would mark it known and drop it silently until the next
        # compaction.
        indexed = indexed_skill_identifiers(
            skill_view(
                runtime.context.require_agent().prompt,
                home=runtime.context.require_meiva_home(),
                environ=runtime.context.require_environ(),
            )
        )

        # An eval has no admitted inbox or standing context. A host-local
        # inbox still establishes the ordinary Meiva Harness head with its host facts.
        notes = context_notes(ctx.feature_registry(), ctx) if standing else []
        if standing and ctx.meiva_harness_host_prompt is not None:
            project = project_skills_note(
                ctx.meiva_harness_host_prompt.workspace,
                ctx.harness,
                now=ctx.require_clock().now(),
                inputs=ctx.timestamp_policy(),
                indexed=indexed,
            )
            if project is not None:
                notes.append(opening_note_message(project))
        logger.info(
            "[init-context] establishing: {} note(s) + {} tail message(s), resume={}",
            len(notes),
            len(reset.tail),
            reset.resume,
        )
        head: list[BaseMessage] = [
            SystemMessage(
                content=build_system_prompt(
                    runtime.context.feature_registry(),
                    runtime.context.require_agent(),
                    catalog=require_model_catalog(runtime.context.require_catalog()),
                    agent_id=runtime.context.identity.agent_id
                    if runtime.context.identity is not None
                    else None,
                    home=runtime.context.require_meiva_home(),
                    environ=runtime.context.require_environ(),
                )
            ),
            *notes,
            *reset.tail,
            *await _open_questions_note(runtime.context, agent_id_from_config(config), reset),
        ]
        update: dict[str, object] = {
            **(cwd_update or {}),
            "messages": head,
            "capabilities": CapabilitiesState(indexed=indexed),
            # Clear the channel: the reset has been served. Written back as
            # the default so a later invocation cannot re-consume this tail.
            "context_reset": ContextReset(),
        }
        return Command[NodeName](update=update, goto=reset.resume)
