"""The shared tail of model calls: build -> invoke -> flatten -> empty-check.

`meiva.web.fetch`'s answer step and `meiva.understand`'s text/media paths each
used to carry their own copy of "build the chat model, invoke it on a
HumanMessage, flatten the response, reject an empty answer with the right
error type". This module is that tail in one place: `extract_text` (pure
flattening), `invoke_response` (invoke with the shared retry discipline,
returning the raw response — the hierarchy generation path needs it
unflattened), `invoke_text` (invoke + flatten + empty-check,
wrapped in the caller's error type), and `answer_text` (build at a reasoning
effort, then invoke) for the prompt-vs-material shape both entry points use.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Protocol
from uuid import UUID

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.agent_slices import ModelOverrides
from base.host.net import resilience
from base.host.net.resilience import extract_retry_after, jittered
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog


# meiva:note
# What the retry tail needs of a chat model or a tool-bound runnable: invoke it on a message
# list, get the model's reply.
class ChatInvoker(Protocol):
    def invoke(self, messages: list[BaseMessage], /) -> AIMessage: ...


# meiva:note
# A response that carries a `content` (a chat model reply, or anything shaped like one).
class _HasContent(Protocol):
    @property
    def content(self) -> object: ...


# meiva:note
# The chat-model builder `answer_text` calls: `factory.build_chat_model`, or a stand-in with the
# same keywords.
class ChatModelBuilder(Protocol):
    def __call__(
        self,
        model: str,
        *,
        reasoning_effort: str | None = None,
        timeout: float | None = None,
        catalog: ModelCatalog,
        keys: ProviderKeys,
        llm_override: str,
        overrides: ModelOverrides,
    ) -> BaseChatModel: ...


# meiva:note
# One provider call and how long it took, in milliseconds. The duration is the plain use of the
# interval clock: nothing here waits or decides on it, and the retry loop around it holds the
# waiting.
def _invoke_timed(runnable: ChatInvoker, messages: list[BaseMessage]) -> tuple[AIMessage, float]:
    started = time.monotonic()
    response = runnable.invoke(messages)
    return response, (time.monotonic() - started) * 1_000


def extract_text(response: _HasContent) -> str:
    """Flatten a model response's content to plain text.

    str passthrough, or join the `text` blocks of a content-list response;
    anything else (a non-text content shape) is stringified.
    """
    # meiva:note
    # A content list may also carry bare str elements; the isinstance guards below
    # are the checks of the shape we handle.
    content = response.content
    if isinstance(content, str):
        return content
    if is_object_list(content):
        blocks: Sequence[object] = content
        texts: list[str] = []
        for block in blocks:
            if is_object_dict(block) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str) and text:
                    texts.append(text)
        return "\n".join(texts)
    return str(content)


def invoke_response(
    runnable: ChatInvoker,
    messages: list[BaseMessage],
    *,
    desc: str,
    error_type: type[Exception],
    retry_attempts: int = 0,
    retry_delay_seconds: float = 2.0,
    retry_max_delay_seconds: float = 30.0,
    retry_jitter: str = "agent",
    model: str | None = None,
    usage_source: str | None = None,
    catalog: ModelCatalog,
    usage_agent_id: UUID | None = None,
    now: Callable[[], datetime],
    sleep: Callable[[float], None] = resilience.retry_sleep,
    rng: random.Random,
) -> BaseMessage:
    """Invoke `runnable` on an already-built message list; return the response.

    The middle of `invoke_text`, split out for callers that need the raw
    response rather than flattened text — the hierarchy generation path sends
    an agent-shaped request through a tool-bound runnable, where a tool-call
    response is a legal intermediate state, not an empty answer.

    `retry_attempts` bounds retries of trusted TRANSIENT provider failures
    (rate limit, 5xx and typed connection/timeout). UNKNOWN errors propagate
    once unchanged; PERMANENT rejections are never retried. Raw HTTP transport
    is normalized only around the model invocation. A timeout on the
    wall-clock budget is the caller's concern (meiva.understand / meiva.web.fetch
    bound the whole call at the batch layer); this function retries the
    provider error classes that a retry can actually flip.

    Retry spacing is exponential backoff with jitter: the base
    `retry_delay_seconds` doubles per attempt (`2 → 4 → 8 → …`) capped at
    `retry_max_delay_seconds`, plus a per-process deterministic phase and
    random ±1s (`base/resilience.jittered`) so neither parallel
    workers nor separate fleet processes re-hit the provider in lockstep
    (thundering herd). When the provider's error carries a `Retry-After`
    header (or `retry-after-ms`) asking for longer than the backoff would
    wait, the header wins (capped at 120s) — mirroring what the provider
    SDKs do internally, but at this layer so a header longer than the SDK's
    60s cap is still respected. The provider SDKs already retry 429/5xx up
    to twice before this loop sees an exception, so this is the second-order
    retry.

    A successful invoke logs its
    `llm_usage` row (with `usage_source` as the discriminator) before
    returning; a daemon call made on an agent's behalf passes `usage_agent_id`
    so the row is attributed to that agent (outside an agent turn nothing else
    would). An exhausted or permanent provider failure raises `error_type`
    with the reason. Unknown errors retain their original type and traceback. Empty-response
    rejection stays with the callers — they differ on what empty means.
    """
    from meiva_harness.lm.errors import (
        ErrorClass,
        emit_provider_error,
        is_retryable_provider_error,
        normalize_provider_transport_error,
        provider_reason,
    )

    retry_attempts = max(0, retry_attempts)  # a negative budget must not empty the loop
    retry_max_delay_seconds = max(retry_delay_seconds, retry_max_delay_seconds)
    response: AIMessage | None = None
    latency_ms: float | None = None
    for attempt in range(retry_attempts + 1):
        try:
            response, latency_ms = _invoke_timed(runnable, messages)
            break
        except Exception as e:
            resolved_model = model or getattr(runnable, "model_name", None)
            event_model = resolved_model if isinstance(resolved_model, str) else "unknown"
            provider_error = normalize_provider_transport_error(e)
            classification = emit_provider_error(
                provider_error, model=event_model, fatal=False, catalog=catalog
            )
            if classification.error_class is ErrorClass.UNKNOWN:
                raise
            retryable = is_retryable_provider_error(provider_error)
            if attempt < retry_attempts and retryable:
                # meiva:note
                # `1 << attempt` is 2**attempt: the stubs type `int ** int` as Any, which the Any
                # rules refuse, so the doubling is written as a shift.
                delay = min(retry_delay_seconds * (1 << attempt), retry_max_delay_seconds)
                retry_after = extract_retry_after(e)
                if retry_after is not None:
                    delay = max(delay, retry_after)
                # Per-process deterministic phase + random ±1s (R2-D
                # jittered) — de-phases retry waves across the fleet.
                sleep(jittered(delay, mode=retry_jitter, rng=rng))
                continue
            raise error_type(
                f"Model call ({desc}) failed after {attempt + 1} attempt(s): {provider_reason(e)}"
            ) from e

    # Unreachable through the loop: every failed attempt raises inside it. The
    # explicit check is for the type checker (response is only assigned on the
    # success path).
    if response is None:
        raise error_type(f"Model call ({desc}) failed: no attempt produced a response")
    resolved_model = model or getattr(runnable, "model_name", None)
    if isinstance(resolved_model, str) and resolved_model:
        from meiva_harness.lm.usage import UsageOptions, log_usage_from_message

        log_usage_from_message(
            response,
            model=resolved_model,
            usage_kind="chat",
            options=UsageOptions(
                latency_ms=latency_ms,
                source=usage_source,
                for_agent_id=usage_agent_id,
            ),
            catalog=catalog,
            now=now(),
        )
    return response


def invoke_text(
    llm: ChatInvoker,
    content: Sequence[str | dict[str, object]],
    *,
    desc: str,
    error_type: type[Exception],
    retry_attempts: int = 0,
    retry_delay_seconds: float = 2.0,
    retry_max_delay_seconds: float = 30.0,
    retry_jitter: str = "agent",
    model: str | None = None,
    usage_source: str | None = None,
    catalog: ModelCatalog,
    now: Callable[[], datetime],
    sleep: Callable[[float], None] = resilience.retry_sleep,
    rng: random.Random,
) -> str:
    """Invoke `llm` on a single HumanMessage of `content`, return flattened text.

    `desc` labels failure messages (e.g. `deepseek-flash, text`, or
    `deepseek-flash for <url>` on the fetch path). A failed invoke or an
    empty (safety-blocked) response raises `error_type` with the reason.
    Retry classes/spacing and the `llm_usage` row are
    `invoke_response`'s contract — this wrapper only builds the single
    HumanMessage and rejects an empty answer.
    """
    from langchain_core.messages import HumanMessage

    response = invoke_response(
        llm,
        [HumanMessage(content=list(content))],
        desc=desc,
        error_type=error_type,
        retry_attempts=retry_attempts,
        retry_delay_seconds=retry_delay_seconds,
        retry_max_delay_seconds=retry_max_delay_seconds,
        retry_jitter=retry_jitter,
        model=model,
        usage_source=usage_source,
        catalog=catalog,
        now=now,
        sleep=sleep,
        rng=rng,
    )
    text = extract_text(response)
    if not text:
        raise error_type(
            f"Model ({desc}) returned empty response (possible safety block). "
            f"response_metadata: {getattr(response, 'response_metadata', None)!r}"
        )
    return text


def answer_text(
    prompt: str,
    material: str,
    *,
    model: str,
    effort: str | ReasoningEffort,
    error_type: type[Exception],
    desc: str,
    build_error: Callable[[str, str], Exception] | None = None,
    retry_attempts: int = 0,
    retry_delay_seconds: float = 2.0,
    retry_max_delay_seconds: float = 30.0,
    timeout: float | None = None,
    usage_source: str | None = None,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    llm_override: str,
    overrides: ModelOverrides,
    build_chat_model: ChatModelBuilder,
    now: Callable[[], datetime],
    sleep: Callable[[float], None] = resilience.retry_sleep,
    rng: random.Random,
) -> str:
    """Build `model` at `effort` and answer `prompt` against `material`.

    The shared tail of `meiva.web.fetch`'s answer step and `meiva.understand`'s
    text path: `build_chat_model(model, reasoning_effort=effort)` then
    `invoke_text`. A build failure (missing API key, an effort the model does not have)
    raises `error_type` — `build_error(model, reason)` when given (caller-specific
    message), else `error_type(reason)`. `retry_attempts` / `retry_delay_seconds` /
    `retry_max_delay_seconds` pass through to `invoke_text`'s
    transient-failure retry; `timeout` is the provider-client request timeout
    (None = provider SDK default). `usage_source` forwards to `invoke_text`.
    """
    try:
        llm = build_chat_model(
            model,
            reasoning_effort=effort,
            timeout=timeout,
            catalog=catalog,
            keys=keys,
            llm_override=llm_override,
            overrides=overrides,
        )
    except (RuntimeError, ValueError) as e:
        from meiva_harness.lm.errors import build_refusal_reason

        reason = build_refusal_reason(e)
        if build_error is not None:
            raise build_error(model, reason) from e
        raise error_type(reason) from e
    from meiva_harness.lm.usage.metering import unmeter

    return invoke_text(
        unmeter(llm),
        [
            {"type": "text", "text": material},
            {"type": "text", "text": prompt},
        ],
        desc=desc,
        error_type=error_type,
        retry_attempts=retry_attempts,
        retry_delay_seconds=retry_delay_seconds,
        retry_max_delay_seconds=retry_max_delay_seconds,
        model=model,
        usage_source=usage_source,
        catalog=catalog,
        now=now,
        sleep=sleep,
        rng=rng,
    )
