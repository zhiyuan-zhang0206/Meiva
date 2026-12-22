__description__ = "Auto-compact history when token count exceeds threshold"


import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Literal, NotRequired, TypedDict
from uuid import UUID

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from langchain_core.messages.modifier import RemoveMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.question_render import reminder_text
from base.agents.to_user.models import DOCUMENT_FILENAME
from base.api_contracts.harness.values import OpenQuestion
from base.host.env.agent_slices import AgentSlices
from base.lm.prompt_tags import HARNESS_NOTICE_TAG
from base.log import logger
from meiva.support.context import MeivaContext
from meiva.support.context.extensions import ExtensionRegistry, activation
from meiva_harness.agent.graph.interrupt import (
    ModelInterruptedError,
    interrupt_halt,
    interruptible_model,
    subscribe_interrupt,
)
from meiva_harness.agent.graph.llm_stream.stream import stream_message
from meiva_harness.agent.hooks import Hook
from meiva_harness.agent.hooks.compact_anchor import SummaryText, closing_request_of
from meiva_harness.agent.hooks.compact_anchor import (
    compose_summary_message as compose_summary_message,
)
from meiva_harness.agent.hooks.history_dump import dump_history, history_dump_note
from meiva_harness.agent.llm.errors import FatalLLMStreamError, FatalProviderError
from meiva_harness.agent.messages import NoteTag, harness_note_message, harness_reminder_message
from meiva_harness.agent.nodes import CLAIM, INIT_CONTEXT, NodeName
from meiva_harness.agent.preparation.prompt.compaction import compact_contract
from meiva_harness.agent.preparation.question_context import read_agent_open_questions
from meiva_harness.agent.state import AgentState, CompactState, ContextReset
from meiva_harness.input_composer.prompt.live import read_compact_doc
from meiva_harness.lm.attach.context_budget import latest_input_tokens, resolve_context_budget
from meiva_harness.lm.catalog import ModelCatalog, require_model_catalog
from meiva_harness.lm.errors import ErrorClass, classify_error, is_retryable_provider_error
from meiva_harness.messages.kwargs import MeivaMsgType, read_meiva_kwargs

COMPACTION_INSTRUCTION = """Context compaction checkpoint: the conversation above is about to be
replaced by the summary you write now. Produce it now as plain text — do not
write code or call any tool; anything other than text is discarded. Write it
exactly as the `meiva.self.compact` contract below specifies: first person, every
section filled, "(none)" only when one genuinely has nothing. Refer to others as
"the user" or "agent N". If a summary already appears above, rewrite it in place
— one flat, updated summary, never a summary nested inside a summary."""


COMPACT_MIN_SUMMARY_CHARS = 1000
COMPACT_MAX_ATTEMPTS = 3


class CompactionFailedError(RuntimeError):
    pass


class EmptyCompactionSummaryError(RuntimeError):
    pass


# meiva:note
# Which failed summary calls are worth another identical request: an empty summary and a transient provider error, as in a turn's llm node. A stall, a truncated or malformed stream and a permanent rejection repeat on the same request, so they end the attempt.
# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
def compaction_retryable(exc: Exception) -> bool:
    if isinstance(exc, (FatalLLMStreamError, FatalProviderError, CompactionFailedError)):
        return False
    return isinstance(exc, EmptyCompactionSummaryError) or is_retryable_provider_error(exc)


# meiva:note
# The failures of a summary call that belong to the model call: an empty summary, a fatal stream or provider failure, or an error the provider classifier recognizes (transient or permanent). Anything else is a programming error and is not turned into a failed compaction, as the llm node does not either.
# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
def compaction_failure(exc: Exception) -> bool:
    if isinstance(exc, (FatalLLMStreamError, FatalProviderError, EmptyCompactionSummaryError)):
        return True
    return classify_error(exc).error_class is not ErrorClass.UNKNOWN


# meiva:note
# The harness notice that tells an agent its compaction did not happen and why, so the failure is part of the history and the timeline rather than a live event only. The history is untouched.
def compact_failure_note(ctx: MeivaContext, reason: str) -> HumanMessage:
    clock = ctx.require_clock()
    now = clock.now()
    return harness_note_message(
        content=(
            f"Compaction failed ({reason}). The history was not changed. "
            "Request compaction again after the cause is resolved."
        ),
        tag=NoteTag.COMPACT_FAILED,
        picked_up_at=now,
        created_at=now,
        inputs=ctx.timestamp_policy(),
    )


# meiva:note
# A failure named by its type: a bare timeout carries no message, and an empty reason hides what failed.
def describe_failure(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def conversation_messages(messages: list[AnyMessage]) -> list[AnyMessage]:
    has_system = bool(messages) and isinstance(messages[0], SystemMessage)
    return messages[1:] if has_system else messages


# meiva:note
# compaction_completed describes an applied replacement, not a request. It counts one completion, measures conversation characters excluding the standing head, omits a ratio for empty history, and attributes reminder_shown only to the version being replaced.
# meiva:link meiva_harness/agent/graph/docs/context-window/preparation.md
def emit_compaction_monitoring(
    messages: list[AnyMessage],
    summary: str,
    *,
    agent_id: UUID,
    compact_kind: str,
    compact: CompactState,
) -> None:
    history_chars = sum(
        len(message.content) if isinstance(message.content, str) else len(str(message.content))
        for message in conversation_messages(messages)
    )
    summary_chars = len(summary)
    summary_history_ratio = summary_chars / history_chars if history_chars else None
    logger.info(
        "compaction completed: {history_chars} history chars -> {summary_chars} summary chars",
        event="compaction_completed",
        agent_id=agent_id,
        compact_kind=compact_kind,
        reminder_shown=(
            compact.reminder_shown and compact.reminder_seen_version == compact.version
        ),
        compactions=1,
        history_chars=history_chars,
        summary_chars=summary_chars,
        summary_history_ratio=summary_history_ratio,
    )


# meiva:note
# Generated compaction appends the shared meiva.self.compact instructions to the complete existing conversation prefix. Empty conversations fail before invocation and empty returned text fails validation; tool-only responses are not summaries.
# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
async def generate_summary(
    messages: list[AnyMessage],
    llm: BaseChatModel,
    slices: AgentSlices,
    *,
    inputs: TimestampPolicy,
    agent_id: UUID,
    catalog: ModelCatalog,
    now: Callable[[], datetime],
) -> SummaryText:
    has_system = bool(messages) and isinstance(messages[0], SystemMessage)
    system_head = messages[:1] if has_system else []
    content_msgs = messages[1:] if has_system else messages

    if not content_msgs:
        raise ValueError("conversation is empty, nothing to compress")

    # meiva:note
    # The checkpoint instruction and the contract it points at are one `<harness-notice>`, so
    # the model reads where the order ends without conflating it with MMH `<system_note>`.
    # meiva:link meiva_harness/agent/messages/docs/message-format.md
    instruction = HumanMessage(
        content=HARNESS_NOTICE_TAG.wrap(
            f"{inputs.prefix()}{COMPACTION_INSTRUCTION}\nmeiva.self.compact contract:\n"
            f"{compact_contract(read_compact_doc())}"
        )
    )
    compaction_input = [*system_head, *content_msgs, instruction]
    response = await stream_message(llm, compaction_input, agent=slices, catalog=catalog)
    model = slices.brain.llm_model
    if isinstance(model, str) and model:
        from meiva_harness.lm.usage import UsageOptions, log_usage_from_message

        # meiva:note
        # The compaction call is an agent's own spend, and the row carries that agent: this
        # process serves several agents, so the ambient identity is None here and a row that
        # falls back to it is `unattributed`.
        await asyncio.to_thread(
            log_usage_from_message,
            response,
            model=model,
            usage_kind="agent",
            options=UsageOptions(for_agent_id=agent_id, source="compaction", stamp_message=True),
            catalog=catalog,
            now=now(),
        )
    summary = response.text
    closing = closing_request_of(response, instruction)
    if not summary.strip():
        raise EmptyCompactionSummaryError(
            f"Compaction LLM returned no text content"
            f" (summarizing {len(content_msgs)} messages,"
            f" response content type {type(response.content).__name__});"
            f" cannot replace history with an empty summary"
        )
    return SummaryText(summary, closing)


def _estimate_tokens(messages: list[AnyMessage]) -> int:
    total_chars = sum(
        len(m.content) if isinstance(m.content, str) else len(str(m.content)) for m in messages
    )
    return total_chars // 4


# meiva:link meiva_harness/agent/graph/docs/context-window/preparation.md
def _context_occupancy(messages: list[AnyMessage]) -> int:
    tokens = latest_input_tokens(messages)
    return tokens if tokens is not None else _estimate_tokens(messages)


# meiva:link meiva_harness/agent/graph/docs/context-window/preparation.md
def _summary_awaits_reply(messages: list[AnyMessage]) -> bool:
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return False
        if isinstance(message, HumanMessage) and read_meiva_kwargs(message).get(
            "meiva_msg_type"
        ) in (
            MeivaMsgType.COMPACT_SUMMARY.value,
            MeivaMsgType.COMPACT_REQUEST.value,
        ):
            return True
    return False


def auto_compact_will_fire(state: AgentState, agent: AgentSlices, *, catalog: ModelCatalog) -> bool:
    if _summary_awaits_reply(state.messages):
        return False
    budget = resolve_context_budget(agent.brain.llm_model, agent.overrides, catalog=catalog)
    if _context_occupancy(state.messages) <= budget.hard_compact_tokens:
        return False
    return bool(conversation_messages(state.messages))


# meiva:note
# Run the compaction summary call up to COMPACT_MAX_ATTEMPTS times while a retryable failure
# occurs (or the reply is shorter than `minimum_chars`). A non-retryable failure propagates
# unchanged so the caller applies its own failure policy; exhaustion raises CompactionFailedError
# carrying the last retryable failure as its cause.
# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
async def summarize_with_retries(
    messages: list[AnyMessage],
    llm: BaseChatModel,
    slices: AgentSlices,
    *,
    inputs: TimestampPolicy,
    agent_id: UUID,
    catalog: ModelCatalog,
    now: Callable[[], datetime],
    label: str,
    event: str,
    minimum_chars: int,
    content_count: int,
) -> str:
    summary: str = ""
    last_error: Exception | None = None
    for attempt in range(1, COMPACT_MAX_ATTEMPTS + 1):
        try:
            summary = await generate_summary(
                messages, llm, slices, agent_id=agent_id, catalog=catalog, now=now, inputs=inputs
            )
        except Exception as e:
            if not compaction_retryable(e):
                raise
            last_error = e
            logger.warning(
                "[{label}] {body}",
                label=label,
                event=event,
                body=f"attempt {attempt}/{COMPACT_MAX_ATTEMPTS}: {describe_failure(e)}; retrying",
            )
            continue
        logger.info(
            "[{label}] {body}",
            label=label,
            event=event,
            body=f"attempt {attempt}/{COMPACT_MAX_ATTEMPTS}: summary {len(summary)} chars",
        )
        if len(summary) >= minimum_chars:
            return summary
        last_error = None
    detail = f"error: {describe_failure(last_error)}" if last_error else f"{len(summary)} chars"
    raise CompactionFailedError(
        f"Compaction produced no usable summary across {COMPACT_MAX_ATTEMPTS}"
        f" attempts (last: {detail}); the model is not following the"
        f" compaction template — refusing to overwrite {content_count} messages"
        f" with a non-summary"
    ) from last_error


# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
async def auto_compact_for_llm(
    state: AgentState,
    runtime: Runtime[MeivaContext],
    config: RunnableConfig,
) -> dict[str, object] | None:
    del config
    if _summary_awaits_reply(state.messages):
        return None
    occupancy = _context_occupancy(state.messages)
    agent = runtime.context.require_agent()
    catalog = require_model_catalog(runtime.context.require_catalog())
    budget = resolve_context_budget(agent.brain.llm_model, agent.overrides, catalog=catalog)
    if occupancy <= budget.hard_compact_tokens:
        return None
    content_msgs = conversation_messages(state.messages)
    if not content_msgs:
        logger.info(
            "[{label}] {body}",
            label="auto-compact",
            event="auto_compact",
            body=f"skip: nothing to compress (no conversation messages), tokens≈{occupancy}",
        )
        return None
    llm = runtime.context.llm
    if llm is None:
        raise RuntimeError("auto_compact_for_llm requires ctx.llm")
    logger.info(
        "[{label}] {body}",
        label="auto-compact",
        event="auto_compact",
        body=f"start: tokens≈{occupancy}, compressing {len(content_msgs)} messages",
    )
    agent_id = runtime.context.require_agent_id()

    try:
        async with subscribe_interrupt(
            agent_id,
            resources=runtime.context.hosted_resources,
        ) as interrupted:
            summary = await interruptible_model(
                summarize_with_retries(
                    list(state.messages),
                    llm,
                    runtime.context.require_agent(),
                    agent_id=agent_id,
                    catalog=catalog,
                    now=runtime.context.require_clock().now,
                    inputs=runtime.context.timestamp_policy(),
                    label="auto-compact",
                    event="auto_compact",
                    minimum_chars=COMPACT_MIN_SUMMARY_CHARS,
                    content_count=len(content_msgs),
                ),
                interrupted,
            )
    except ModelInterruptedError as interrupt:
        return {**interrupt_halt(interrupt.reason), "goto": CLAIM}

    logger.info(
        "[{label}] {body}",
        label="auto-compact",
        event="auto_compact",
        body=f"done: summary {len(summary)} chars",
    )

    return dict(
        replace_history(state, runtime.context, summary, agent_id=agent_id, compact_kind="auto")
    )


# meiva:note
# The state update that replaces the working context with a summary: the messages channel cleared,
# the `context_reset` that `init_context` serves, and the `goto` that sends the graph there.
# `replace_history` adds the next compact segment.
# A TypedDict, so the claim node and the hook read each key as the type it was written with.
class CompactTransition(TypedDict):
    messages: list[RemoveMessage]
    context_reset: ContextReset
    goto: NodeName
    compact: NotRequired[CompactState]


# meiva:link meiva_harness/agent/graph/docs/context-window/replacement.md
def build_compact_transition(
    summary: str,
    *,
    inputs: TimestampPolicy,
    resume: NodeName,
    extra_msgs: list[AnyMessage] | None = None,
    summary_kwargs: dict[str, object] | None = None,
) -> CompactTransition:
    summary_msg_kwargs = summary_kwargs or {}
    tail_msgs: list[AnyMessage] = [
        HumanMessage(
            content=compose_summary_message(summary, inputs=inputs),
            **summary_msg_kwargs,
        ),
    ]
    if extra_msgs:
        tail_msgs.extend(extra_msgs)
    return {
        "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES)],
        "context_reset": ContextReset(
            tail=tail_msgs,
            resume=resume,
        ),
        "goto": INIT_CONTEXT,
    }


# meiva:note
# Replace the working context with a finished summary in the middle of a turn, which then goes on:
# the automatic compaction above and `meiva.self.compact` both end here. The history is dumped
# before it is cleared.
def replace_history(
    state: AgentState,
    ctx: MeivaContext,
    summary: str,
    *,
    agent_id: UUID,
    compact_kind: Literal["auto", "compact_summary"],
) -> CompactTransition:
    emit_compaction_monitoring(
        state.messages,
        summary,
        agent_id=agent_id,
        compact_kind=compact_kind,
        compact=state.compact,
    )
    now = ctx.require_clock().now()
    dump_path = dump_history(
        state.messages,
        ctx.agent_workspace(),
        ctx.require_agent().history_dump,
        now=now,
    )
    summary_extras: dict[str, object] = {
        "meiva_msg_type": MeivaMsgType.COMPACT_SUMMARY.value,
        "meiva_created_at": now.isoformat(),
    }
    transition = build_compact_transition(
        summary,
        resume=CLAIM,
        extra_msgs=(
            [history_dump_note(dump_path, created_at=now, inputs=ctx.timestamp_policy())]
            if dump_path is not None
            else None
        ),
        summary_kwargs={"additional_kwargs": summary_extras},
        inputs=ctx.timestamp_policy(),
    )
    transition["compact"] = state.compact.next_segment()
    return transition


COMPACT_REMINDER_NOTE = (
    "Your working context has reached the soft compaction threshold. "
    "Wind down this context now: finish only the immediate safe step, "
    "persist new durable information, and complete the preparation below. "
    "Then call meiva.self.compact(summary) before starting further substantive work. "
    "Keep preparation brief; do not start a new investigation or wait for the "
    "hard limit, where automatic compaction cannot run file-writing tools. "
    "Write the summary as its docstring specifies. "
    "Read meiva.help(meiva.self.compact) if you need the contract."
)


# meiva:link meiva_harness/agent/graph/docs/context-window/preparation.md
def _reminder_content(
    agent: AgentSlices,
    *,
    catalog: ModelCatalog,
    extensions: ExtensionRegistry,
    open_questions: Sequence[OpenQuestion],
) -> str:
    parts = [COMPACT_REMINDER_NOTE]
    if agent.read("agent", "workspace_in_system_prompt"):
        parts.append(
            f"Update your workspace's `{DOCUMENT_FILENAME}` shared with the user if it is stale: "
            "preserve current results, decisions, open questions and next steps; "
            "remove outdated status, within the panel's soft word limit — links and images "
            "render for the user, so detail can live in linked files. Edit in place, "
            "without a separate notification."
        )
    questions = reminder_text(open_questions)
    if questions:
        parts.append(questions)
    for plugin, section in extensions.compact_reminder_sections():
        contribution = section(agent, catalog=catalog)
        if not isinstance(contribution, str):
            raise TypeError(f"{plugin}.{section.__name__} must return reminder text")
        if contribution.strip():
            parts.append(f"[{plugin}]\n{contribution.strip()}")
            activation.record(
                plugin,
                "compactReminderSections",
                section.__name__,
                model=agent.brain.llm_model,
                detail=f"chars={len(contribution)}",
            )
    return "\n\n".join(parts)


# meiva:note
# Whether the wind-down reminder is owed now: the context is over the soft threshold, holds a
# conversation, and the reminder was not already shown for this compaction version.
# meiva:link meiva_harness/agent/graph/docs/context-window/preparation.md
def reminder_due(state: AgentState, agent: AgentSlices, *, catalog: ModelCatalog) -> bool:
    occupancy = _context_occupancy(state.messages)
    soft = resolve_context_budget(
        agent.brain.llm_model, agent.overrides, catalog=catalog
    ).soft_compact_tokens
    if occupancy <= soft or not conversation_messages(state.messages):
        return False
    compact = state.compact
    shown = compact.reminder_shown and compact.reminder_seen_version >= compact.version
    return not shown


# meiva:link meiva_harness/agent/graph/docs/context-window/preparation.md
def compact_reminder_update(
    state: AgentState,
    agent: AgentSlices,
    *,
    inputs: TimestampPolicy,
    catalog: ModelCatalog,
    extensions: ExtensionRegistry,
    open_questions: Sequence[OpenQuestion],
    now: datetime,
) -> dict[str, object] | None:
    if not reminder_due(state, agent, catalog=catalog):
        return None
    compact: CompactState = state.compact
    seen = max(compact.reminder_seen_version, compact.version)
    logger.info(
        "[{label}] {body}",
        label="compact-reminder",
        event="compact_reminder",
        body=f"injecting wind-down note, tokens≈{_context_occupancy(state.messages)}",
    )
    note = harness_reminder_message(
        content=_reminder_content(
            agent, catalog=catalog, extensions=extensions, open_questions=open_questions
        ),
        tag=NoteTag.COMPACT_REMINDER,
        picked_up_at=now,
        created_at=now,
        inputs=inputs,
    )
    return {
        "messages": [note],
        "compact": compact.model_copy(
            update={"reminder_shown": True, "reminder_seen_version": seen}
        ),
    }


class _CompactReminderHook(Hook):
    async def __call__(
        self,
        state: AgentState,
        runtime: Runtime[MeivaContext],
        _config: RunnableConfig,
        /,
    ) -> dict[str, object] | None:
        agent = runtime.context.require_agent()
        catalog = require_model_catalog(runtime.context.require_catalog())
        if _summary_awaits_reply(state.messages) or auto_compact_will_fire(
            state, agent, catalog=catalog
        ):
            return None
        if not reminder_due(state, agent, catalog=catalog):
            return None
        owner = runtime.context.identity.agent_id if runtime.context.identity else None
        return compact_reminder_update(
            state,
            agent,
            catalog=catalog,
            extensions=runtime.context.feature_registry(),
            open_questions=await read_agent_open_questions(runtime.context, owner),
            now=runtime.context.require_clock().now(),
            inputs=runtime.context.timestamp_policy(),
        )


compact_reminder = _CompactReminderHook()
