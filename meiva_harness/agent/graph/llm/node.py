from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Sequence
from datetime import datetime
from functools import partial
from typing import Literal, NoReturn, TypeGuard, get_args
from uuid import UUID

from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command

from base.api_contracts.conversation.user_delivery import UserDeliveryMode
from base.api_contracts.ended_with import BUDGET
from base.api_contracts.harness.values import NoteTag
from base.api_contracts.runtime_event import format_utc_ms
from base.clock.ids import new_uuid
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from base.log import logger
from meiva.support.context import MeivaContext
from meiva_harness.agent import state as _state
from meiva_harness.agent.graph._callbacks import StreamObserver
from meiva_harness.agent.graph._shared import require_meiva_harness
from meiva_harness.agent.graph.hooks.compact import auto_compact_for_llm
from meiva_harness.agent.graph.llm_stream.chunk import settle_reply
from meiva_harness.agent.graph.llm_stream.chunk import validate_stop_reason as validate_stop_reason
from meiva_harness.agent.graph.node_log import node_lifecycle
from meiva_harness.agent.graph.tool_calls import code_from_args
from meiva_harness.agent.llm.errors import (
    FatalLLMStreamError,
    FatalProviderError,
    LLMRetryBudgetExceededError,
    LLMStreamTruncatedError,
)
from meiva_harness.agent.llm.usage import log_llm_usage
from meiva_harness.agent.nodes import BEFORE_TURN, CLAIM, EXEC
from meiva_harness.input_composer.message import harness_note_message
from meiva_harness.input_composer.reply_visibility import (
    has_invalid_reply_visibility,
    reply_visibility_note,
)
from meiva_harness.lm.catalog import ModelCatalog, require_model_catalog
from meiva_harness.lm.reasoning import dropped_thinking_model
from meiva_harness.messages.kwargs import read_meiva_kwargs

from ._backoff import WAIT_JITTER_SPAN_S, Attempt, RetryPolicy, assess_failure, budget_spent
from ._cancel import race_stream_vs_cancel
from ._retry import record_remaining, retry_policy, retry_wait
from ._stream import stream_llm
from .goto import LlmGoto


def _log_llm_retry_duration(
    attempt: Attempt,
    *,
    outcome: Literal["succeeded", "attempts_exhausted", "budget_exhausted"],
    now: float,
) -> None:
    if attempt.number < 2:
        return
    logger.info(
        "LLM retry sequence {outcome} after {duration_seconds:.2f}s",
        event="llm_retry",
        outcome=outcome,
        duration_seconds=attempt.elapsed_seconds(now),
    )


def _raise_retry_budget_exhausted(attempt: int, policy: RetryPolicy) -> NoReturn:
    raise LLMRetryBudgetExceededError(
        "LLM retry wall-clock budget "
        f"({policy.max_total_seconds:.0f}s) exhausted before attempt {attempt}"
    )


async def _finalize_turn_observability(
    agent_id: UUID,
    final_msg: AIMessage,
    *,
    handler: StreamObserver,
    model: str,
    non_human_wake: bool,
    catalog: ModelCatalog,
    now: datetime,
) -> None:
    kw = read_meiva_kwargs(final_msg)
    kw["meiva_created_at"] = now.isoformat()
    kw["meiva_explicit_visibility"] = True
    kw["meiva_user_delivery_mode"] = UserDeliveryMode.PREFIX.value
    if non_human_wake:
        kw["meiva_non_human_wake"] = True
    reasoning_ms_by_block = handler.reasoning_ms_by_block
    if reasoning_ms_by_block:
        kw["meiva_reasoning_ms_by_block"] = {
            str(block_idx): ms for block_idx, ms in reasoning_ms_by_block.items()
        }
    block_ended_at = handler.block_ended_at
    if block_ended_at:
        kw["meiva_block_ended_at"] = {
            str(block_idx): format_utc_ms(ts) for block_idx, ts in block_ended_at.items()
        }
    await asyncio.to_thread(
        log_llm_usage,
        final_msg,
        model=model,
        agent_id=agent_id,
        catalog=catalog,
        now=now,
        latency_ms=handler.llm_latency_ms,
        decode_ms=handler.llm_decode_ms,
    )


async def llm_node(
    state: _state.AgentState,
    runtime: Runtime[MeivaContext],
    config: RunnableConfig,
    *,
    rng: random.Random,
) -> Command[LlmGoto]:
    require_meiva_harness(runtime.context.harness)
    agent_id = runtime.context.require_agent_id()
    policy = retry_policy(
        runtime.context.require_agent(),
        require_model_catalog(runtime.context.require_catalog()),
        agent_id,
    )
    first_started_at = runtime.context.require_clock().now().timestamp()
    failed = 0
    while True:
        try:
            attempt = Attempt(failed + 1, first_started_at)
            return await llm_attempt(state, runtime, config, attempt)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            failed += 1
            jitter_seconds = rng.uniform(0, WAIT_JITTER_SPAN_S)
            wait = retry_wait(exc, failed, policy=policy, jitter_seconds=jitter_seconds)
            if wait is None:
                raise
            await asyncio.sleep(wait)
            logger.info(
                "Retrying the llm node after {wait:.2f}s (failed try {failed}): {error}",
                wait=wait,
                failed=failed,
                error=f"{type(exc).__name__}: {exc}",
            )


def _enforce_retry_budget(attempt: Attempt, policy: RetryPolicy, *, now: float) -> None:
    if budget_spent(attempt, now, policy):
        _log_llm_retry_duration(attempt, outcome="budget_exhausted", now=now)
        _raise_retry_budget_exhausted(attempt.number, policy)


def _note_failed_attempt(
    exc: BaseException,
    attempt: Attempt,
    runtime: Runtime[MeivaContext],
    agent_id: UUID,
    policy: RetryPolicy,
) -> None:
    runtime.context.turn_progress.mark(agent_id)
    if not isinstance(exc, Exception):
        return
    now = runtime.context.require_clock().now().timestamp()
    failed = assess_failure(
        attempt,
        now,
        policy,
        budget_error=isinstance(exc, LLMRetryBudgetExceededError),
        fatal=isinstance(exc, (FatalLLMStreamError, FatalProviderError)),
    )
    if failed.ended is not None:
        _log_llm_retry_duration(attempt, outcome=failed.ended, now=now)
    record_remaining(exc, failed.remaining_seconds)


# meiva:note
# `_model_halted` decides which attempts hold their record for the turn boundary: the ones
# that stopped the model loop themselves. A cancelled attempt returns halted too, but commits
# no message — its partial generation was discarded — so it is not a turn-end decision and
# keeps the plain record.
def _model_halted(update: object) -> bool:
    if not is_object_dict(update):
        return False
    return update.get("halted") is True and "messages" in update


# meiva:note
# A compact update names its `goto` as a plain value; prove it is one of the llm node's routing
# values (`LlmGoto` itself is the owner of that list) before the graph routes on it.
def _is_llm_goto(value: object) -> TypeGuard[LlmGoto]:
    return isinstance(value, str) and value in get_args(LlmGoto)


# meiva:note
# Whether a budget rail, rather than a provider or a code fault, ended the turn.
def _spent_budget(exc: BaseException) -> bool:
    return isinstance(exc, (LLMRetryBudgetExceededError, LLMStreamTruncatedError))


# meiva:note
# Every turn_end record carries its owning agent's id, passed explicitly at the emit site: the process-wide log binding is the no-agent sentinel and the Inspector activity projection drops unattributed records. The record of an attempt that halts the model loop is emitted by the turn boundary instead (claim), which is the only place that knows whether the turn ended there and the reason it ended with.
# meiva:link meiva_harness/agent/graph/llm/docs/turn-records.md
async def llm_attempt(
    state: _state.AgentState,
    runtime: Runtime[MeivaContext],
    config: RunnableConfig,
    attempt: Attempt,
) -> Command[LlmGoto]:
    turn_start = time.monotonic()
    agent_id = runtime.context.require_agent_id()
    policy = retry_policy(
        runtime.context.require_agent(),
        require_model_catalog(runtime.context.require_catalog()),
        agent_id,
    )
    async with node_lifecycle(
        "llm",
        messages=state.messages,
        agent_id=agent_id,
        turn_progress=runtime.context.turn_progress,
        meiva_harness_turn=runtime.context.meiva_harness_turn,
        context_version=state.compact.version,
    ):
        try:
            _enforce_retry_budget(
                attempt,
                policy,
                now=runtime.context.require_clock().now().timestamp(),
            )
            result = await _llm_node_impl(state, runtime, config)
        except BaseException as exc:
            _note_failed_attempt(exc, attempt, runtime, agent_id, policy)
            logger.opt(exception=True).warning(
                "turn ended in {duration_seconds:.2f}s ok=False — _llm_node_impl raised",
                event="turn_end",
                agent_id=agent_id,
                duration_seconds=time.monotonic() - turn_start,
                ok=False,
                **({"ended_with": BUDGET} if _spent_budget(exc) else {}),
            )
            raise
        else:
            _log_llm_retry_duration(
                attempt,
                outcome="succeeded",
                now=runtime.context.require_clock().now().timestamp(),
            )
            # meiva:note
            # `Command.update` is typed `Any` by langgraph; read it as `object` and narrow once,
            # so the halt predicate and the two channel writes below stay checked.
            update = object_of(getattr, result, "update")
            if is_object_dict(update) and _model_halted(update):
                # meiva:note
                # The model stopped on its own, so this attempt's record belongs to the turn
                # boundary: only claim knows whether the turn ends here, and only the agent
                # knows why it stopped. Hold the measured call; the boundary emits it once.
                update["turn_end_held_seconds"] = time.monotonic() - turn_start
            else:
                logger.info(
                    "turn ended in {duration_seconds:.2f}s ok=True",
                    event="turn_end",
                    agent_id=agent_id,
                    duration_seconds=time.monotonic() - turn_start,
                    ok=True,
                )
            return result


def _is_reply_correction(messages: Sequence[BaseMessage]) -> bool:
    for message in reversed(messages):
        kwargs = read_meiva_kwargs(message)
        if kwargs.get("meiva_note_tag") == NoteTag.REPLY_VISIBILITY:
            return True
        if kwargs.get("meiva_inbound_id") is not None:
            return False
    return False


# meiva:note
# The first reply the provider gave without the history's earlier thinking says so in the history
# and the timeline; the replies after it carry the same mark and add nothing. The recovery itself is
# the provider's (`lm/providers/anthropic/prefix_recovery.py`).
def _dropped_thinking_notes(
    history: Sequence[BaseMessage], reply: AIMessage, ctx: MeivaContext
) -> list[HumanMessage]:
    if dropped_thinking_model(reply) is None or any(map(dropped_thinking_model, history)):
        return []
    now = ctx.require_clock().now()
    return [
        harness_note_message(
            content=(
                "The model provider refused this conversation because content before your earlier "
                "thinking had changed. The request was sent again and answered without that "
                "thinking. Every message and tool result is still here; rebuild any reasoning you "
                "still need from them."
            ),
            tag=NoteTag.THINKING_DROPPED,
            picked_up_at=now,
            created_at=now,
            inputs=ctx.timestamp_policy(),
        )
    ]


async def _llm_node_impl(
    state: _state.AgentState,
    runtime: Runtime[MeivaContext],
    config: RunnableConfig,
) -> Command[LlmGoto]:
    ctx = runtime.context
    if ctx.llm is None:
        raise RuntimeError("_llm_node_impl requires ctx.llm")
    llm = ctx.llm
    agent_id = runtime.context.require_agent_id()

    compacted = await auto_compact_for_llm(state, runtime, config)
    if compacted is not None:
        goto = object_mapping(compacted).get("goto")
        if not _is_llm_goto(goto):
            raise TypeError(f"a compact update must name one of {get_args(LlmGoto)}, not {goto!r}")
        # meiva:note
        # The routing value rides the command, not the state update: drop it from the delta
        # before the graph applies the rest of the compact hook's channels.
        del compacted["goto"]
        return Command[LlmGoto](update=compacted, goto=goto)

    message_id = str(new_uuid(ctx.require_rng()))
    handler = StreamObserver(
        agent_id,
        turn_progress=ctx.turn_progress,
        now_utc=ctx.require_clock().now,
        on_chunk=None if ctx.observe_message is None else partial(ctx.observe_message, message_id),
    )

    chunks: list[AIMessageChunk] = []

    messages = list(state.messages)
    if ctx.observe_context is not None:
        ctx.observe_context(messages)

    cancelled_cmd = await race_stream_vs_cancel(
        ctx,
        agent_id,
        stream_llm(
            llm,
            messages,
            chunks=chunks,
            handler=handler,
            agent=ctx.require_agent(),
            catalog=require_model_catalog(ctx.require_catalog()),
            monotonic=time.monotonic,
        ),
        handler,
    )
    if cancelled_cmd is not None:
        return cancelled_cmd

    if not chunks:
        empty_kw = {"meiva_non_human_wake": True} if state.non_human_wake else {}
        return Command[LlmGoto](
            update={"messages": [AIMessage(content="", additional_kwargs=empty_kw)]},
            goto=EXEC,
        )
    catalog = require_model_catalog(ctx.require_catalog())
    final_msg = await settle_reply(
        chunks,
        book=partial(
            _finalize_turn_observability,
            agent_id,
            handler=handler,
            model=ctx.require_agent().brain.llm_model,
            non_human_wake=state.non_human_wake,
            catalog=catalog,
            now=ctx.require_clock().now(),
        ),
        catalog=catalog,
    )
    final_msg.id = message_id

    text = final_msg.text
    if text:
        logger.info("[text] {body}", event="text", body=text)
    ctx.turn_progress.mark(agent_id)
    if ctx.observe_message is not None:
        ctx.observe_message(message_id, final_msg)

    notes = _dropped_thinking_notes(state.messages, final_msg, ctx)
    if not final_msg.tool_calls:
        if has_invalid_reply_visibility(final_msg) and not _is_reply_correction(state.messages):
            note = reply_visibility_note(
                ctx.require_clock().now(), inputs=runtime.context.timestamp_policy()
            )
            return Command[LlmGoto](
                update={"messages": [final_msg, *notes, note], "halted": False},
                goto=BEFORE_TURN,
            )
        logger.info("[halt] {body}", event="halt", body="no tool_call (idle)", agent_id=agent_id)
        return Command[LlmGoto](
            update={"messages": [final_msg, *notes], "halted": True},
            goto=CLAIM,
        )
    logger.info(
        "[code] {body}",
        event="code",
        body=code_from_args(final_msg.tool_calls[0]["args"], source="llm final_msg tool_call"),
        agent_id=agent_id,
    )
    # meiva:note
    # A note may not separate a tool call from its result, so exec appends it after the results.
    return Command[LlmGoto](
        update={"messages": [final_msg], "pending_exec_notes": notes}, goto=EXEC
    )
