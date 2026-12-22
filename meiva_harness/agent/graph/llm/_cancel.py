"""Cancel race for the llm node — streaming task vs durable-interrupt event.

``race_stream_vs_cancel`` races the streaming coroutine against the
``subscribe_interrupt`` cancel event and decides which won: a cancel that
fires first discards the partial generation and returns the halted Command
(goto=after_exec, so claim dispatches the inbound); a completed stream
propagates classified provider errors and returns None.

Split out of ``node.py``; the goto type both
share lives in ``goto.py``.
"""

from __future__ import annotations

from collections.abc import Coroutine
from uuid import UUID

from langgraph.types import Command

from base.log import logger
from meiva.support.context import MeivaContext
from meiva_harness.agent.graph._callbacks import StreamObserver
from meiva_harness.agent.graph.interrupt import (
    ModelInterruptedError,
    interrupt_halt,
    interruptible_model,
    subscribe_interrupt,
)
from meiva_harness.agent.llm.errors import LLMStreamError, classify_and_log_provider_error
from meiva_harness.agent.nodes import CLAIM
from meiva_harness.lm.catalog import require_model_catalog

from .goto import LlmGoto


# meiva:note
# Race the streaming task against the durable-interrupt cancel event.
#
#     Returns the cancelled Command (halted=True → after_exec, so claim
#     dispatches the inbound) when the cancel event fires first; returns None
#     once the stream completed cleanly (stream exceptions propagate, with the
#     provider-error classification applied).
#
#     subscribe_interrupt is RAII: on node entry it watches for a durable
#     interrupt inbound (kind interrupt/terminate) by polling the durable queue,
#     with an initial SELECT. On context
#     exit the watcher is cancelled. A missed signal is not lost — it stays a
#     pending row the claim node dispatches next pass.
# Clean discard: an interrupted generation is dropped whole, never
# committed to history. Generating text has no side effects — the
# honest record is "the user interrupted before I said anything",
# so there is nothing to preserve. And because no complete
# AIMessage is committed, there is no dangling tool_use owing a
# tool_result: the discard leaves history API-valid with zero
# repair messages. (Code execution is the opposite case — once a
# tool_use is committed, exec_node emits a matching [cancelled by
# user] tool_result on the soft-cancel path. A hard cancel
# (SIGTERM/restart/stop -> asyncio.CancelledError) can still kill
# the process before that write lands; the dangling-tool_use
# repair (meiva_harness/agent/hooks/repair.py) backfills the tool_result at the
# next boot / before_llm pass.) Return halted rather than
# raising CancelledError (a BaseException that made asyncio.run
# silently exit the process). chunks
# accumulated so far are intentionally ignored.
# Classify the provider exception (meiva_harness.lm.errors.classify_error) and
# log the structured (error_class, provider, status) for the postmortem.
# A PERMANENT class (400 context length / schema, 401/402/403 auth /
# billing / forbidden, 404 unknown model, 422 schema) or a configured
# fatal error type (e.g. engine_overloaded_error returned by the stream) becomes a FatalProviderError:
# the retry policy skips it and the host settles the turn to idle
# instead of exhausting the full backoff budget and dying into
# terminated. TRANSIENT errors reach the explicit retry predicate;
# UNKNOWN errors propagate once with their original traceback.
# finish: observe the remaining partial-JSON code increment and close the
# active block's end time. Not called on the cancel path: a cancelled
# generation is discarded whole.
async def race_stream_vs_cancel(
    ctx: MeivaContext,
    agent_id: UUID,
    stream_coro: Coroutine[object, object, None],
    handler: StreamObserver,
) -> Command[LlmGoto] | None:
    async with subscribe_interrupt(
        agent_id,
        resources=ctx.hosted_resources,
    ) as cancel_event:
        try:
            await interruptible_model(stream_coro, cancel_event)
        except ModelInterruptedError as interrupted:
            logger.info(
                "[{label}] {body}",
                label="llm-cancelled",
                body="discarded partial generation",
                event="llm_cancelled",
            )
            return Command[LlmGoto](update=interrupt_halt(interrupted.reason), goto=CLAIM)

        except LLMStreamError:
            raise
        except Exception as e:
            fatal = classify_and_log_provider_error(
                e, ctx.require_agent(), catalog=require_model_catalog(ctx.require_catalog())
            )
            if fatal is not None:
                raise fatal from e
            raise
        handler.finish()
        return None
