# LLM stream failures, validation, and retry policy

## Provider classification and fatal taxonomy

- **Provider exception classification** (`meiva_harness/lm/errors.py:classify_error`): official LangChain `ModelError.is_retryable` and actual SDK types distinguish trusted `TRANSIENT` failures from deterministic `PERMANENT` rejections. `UNKNOWN` errors propagate once unchanged; unrelated attributes or arbitrary causes cannot grant retry authority. Raw HTTPX transport is normalized only at the model invoke/iterator await, excluding output callbacks and unrelated services. `emit_provider_error` records the shared classification and billing signal; `meiva_harness/agent/llm/errors.py:classify_and_log_provider_error` applies the configured fatal-provider policy (`FatalProviderError`).
- **One 400 is recovered below the classifier** (`meiva_harness/lm/providers/anthropic/prefix_recovery.py`): a claude history refused because its prefix changed (`bound to a different conversation`) is resent once with `drop_block`, for turn and compaction requests alike, with a `thinking_prefix_mismatch` warning. Every other 400, and a refused resend, is classified as above.
- **Turn-abort settlement hierarchy** (`meiva_harness/agent/llm/errors.py`): permanent rejections (`FatalProviderError`), stream stalls (`LLMStreamStallTimeoutError`), retry-budget expiry (`LLMRetryBudgetExceededError`) and protocol aborts (`LLMStreamCorruptedError`, `LLMStreamUnexpectedStopReasonError`, `LLMStreamTruncatedError`) end the current turn with diagnostics. The stream aborts subclass `FatalLLMStreamError`, which the retry policy never re-streams; `llm_node` re-raises the original retryable provider error when its retry cap is exhausted. Every such failure leaves the graph. The Meiva Harness ends the turn with `TurnFaulted` and the text of `meiva_harness/agent/llm/failure_text.py`, which names the provider, the reason and what to do, and never quotes the provider. The Host records a failed turn, shows that text in the timeline and does not run the turn again; the user's next message starts a new session. Context overflow requires explicit compaction rather than a model-free history wipe.

## Chunk assembly and stop-reason validation

`meiva_harness/agent/graph/llm_stream/chunk.py:assemble_final_message` folds streamed `AIMessageChunk` frames into one `AIMessage` and validates protocol completeness in order:

1. `sanitize_thinking_blocks` repairs the established DeepSeek missing-`thinking`-field drift in place (`thinking=""`).
2. `validate_stop_reason` checks missing (`LLMStreamCorruptedError`), truncated (`LLMStreamTruncatedError`), or unexpected (`LLMStreamUnexpectedStopReasonError`) terminal reasons, and rejects a tool-claiming stop reason whose `final_msg.tool_calls` is empty and any tool call whose arguments cannot be parsed (`LLMStreamCorruptedError`). The terminal reason alone tells a whole reply from a stream cut off before its terminal frame.
3. A whole reply without `usage_metadata` is kept. Chat Completions providers send usage in a chunk after the one with `finish_reason`, so a stream can end between them. The call is booked unpriced and `messages/occupancy.py` estimates the occupancy from the last reading.

Protocol validation failures raise once without automatic re-streaming and keep the failed turn visible.

## Bounded transient retry shell

The retry loop in `meiva_harness/agent/graph/llm/node.py:llm_node` is a thin shell over values. `meiva_harness/agent/graph/llm/_retry.py:retry_policy` reads the agent's lm config once, with the model's try cap resolved, into a frozen `RetryPolicy`; `meiva_harness/agent/graph/llm/_backoff.py` (a `strict` module) answers from values only: the next wait (`backoff_wait`: policy, tries failed, the budget the failed try recorded, a jitter roll), whether the budget is spent (`budget_spent`), and which limit a failed try hit (`assess_failure`). The shell reads the wall clock, draws the jitter from the generator `build_graph` handed it, sleeps, and logs. Tests assert the plan with values (`tests/test_backoff.py`, `test_deadlines.py`) and run the loop through a scripted chat model with small configured intervals.

The node retries trusted 429/transport/server failures under the per-model attempt cap and total wall-clock budget, with bounded backoff. Provider SDK construction keeps its existing finite retries. `llm_retry` records the final node retry duration. No retry re-enters the graph or repeats code execution.
