# meiva:note
# The turn boundary's `turn_end` record: the halted model call, emitted once, with its reason.
#
# `claim` is the one node that decides whether a graph invocation — one turn — ends. The
# model call that stopped the loop held its record instead of emitting it
# (`meiva_harness/agent/graph/llm/node.py`): whether it was the turn's last call is decided here, not
# there. This module turns that held call into the record, with the reason produced at this
# decision point:
#
# - the agent's own declaration, when it made one (validated where it entered the state);
# - `no_input` when nothing more arrived and nothing was declared;
# - no reason at all when the turn continues past the halt, or when a lifecycle command
#   (restart) ended it — recording `no_input` for those would be a guess about
#   a turn the loop did not end by running out of input.
#
# The held call and any declaration are cleared in the same update, so neither reaches the
# next turn. A declaration made mid-turn survives the claim pass between the code run that
# made it and the model call that follows — only a turn that ends or a halt that is emitted
# clears it.
# meiva:link meiva_harness/agent/graph/llm/docs/turn-records.md

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import replace
from uuid import UUID

from langgraph.types import Command

from base.api_contracts.ended_with import NO_INPUT
from base.log import logger
from base.native_process.runtime_incarnation import MEIVA_HARNESS_CHECKPOINT_CHANNEL
from meiva.support.context import MeivaContext
from meiva_harness.agent import state as _state
from meiva_harness.agent.nodes import END


# meiva:note
# Whether this return ends the turn, rather than continuing it into another round. A
# restart command also ends the invocation, but the loop did not end
# that turn by running out of input, so it carries no reason of its own.
def _ends_turn[G: Hashable](command: Command[G]) -> bool:
    update: dict[str, object] = dict(command.update or {})
    return command.goto == END and not (
        update.get("exit_requested") or update.get("restart_requested")
    )


# meiva:note
# Emit the record a halting model call held, now that this turn's fate is decided. Returns
# `command` untouched when the turn has nothing to settle — the common case, and the reason
# this costs two attribute reads per claim pass. The declaration is spent here: the turn
# ended with it, or the halt it belonged to has just been emitted.
def settle_turn_end[G: Hashable](
    state: _state.AgentState, command: Command[G], agent_id: UUID
) -> Command[G]:
    held = state.turn_end_held_seconds
    ending = _ends_turn(command)
    if held is None and not (ending and state.ended_with is not None):
        return command
    update = dict(command.update or {})
    if held is not None:
        ended_with = (state.ended_with or NO_INPUT) if ending else None
        fields: dict[str, object] = {"ended_with": ended_with} if ended_with else {}
        if ended_with and state.ended_with_reason:
            fields["ended_with_reason"] = state.ended_with_reason
        logger.info(
            "turn ended in {duration_seconds:.2f}s ok=True",
            event="turn_end",
            agent_id=agent_id,
            duration_seconds=held,
            ok=True,
            **fields,
        )
        update["turn_end_held_seconds"] = None
    update["ended_with"] = None
    update["ended_with_reason"] = None
    return Command[G](goto=command.goto, update=update)


def with_meiva_harness_checkpoint[G: Hashable](
    ctx: MeivaContext, command: Command[G]
) -> Command[G]:
    turn = ctx.meiva_harness_turn
    if turn is None:
        return command
    update = dict(command.update or {})
    final = command.goto == END
    checkpoint = turn.checkpoint(final=final, publish_deferrals=True)
    if final or checkpoint["stop_receipts"]:
        update.setdefault("messages", [])
    update[MEIVA_HARNESS_CHECKPOINT_CHANNEL] = checkpoint
    return replace(command, update=update)


def record_stop_evidence[G: Hashable](ctx: MeivaContext, command: Command[G]) -> Command[G]:
    if ctx.meiva_harness_turn is not None and ctx.meiva_harness_turn.first_stop is not None:
        return with_meiva_harness_checkpoint(ctx, command)
    return command
