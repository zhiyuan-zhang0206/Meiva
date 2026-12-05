# Reply Suggestion

After an agent's turn the web console shows model-chosen reply candidates in the empty
composer's placeholder, using its ordinary font and colour. Several candidates carry a
`[1/3]` position marker. Up/Down moves through them, stopping at the first and last
(no wrap-around); Right fills the selected text and places the caret at its end, without
the marker. Enter then sends the draft.

Context and explicit feedback are owned by [Suggestion context and feedback](context-feedback.md).

## Trigger (frontend)

[Trigger (frontend)](trigger.md) — the frontend hook and component state that request, own and render the candidates.

## Route

`POST /api/agents/{agent_id}/reply-suggestion` answers `{suggestions, reason, offer_id}`. `suggestions`
is an empty array exactly when `reason` is set: `disabled`, `agent_not_idle`, `no_agent_text`,
`not_useful`, `gate_failed`, `generation_failed`, `invalid_generation`. Every one is
a 200. An unknown agent is 404 and an unreadable checkpoint is the history read's 503.
An unavailable model catalog returns the gateway's `model_catalog_unavailable`
503. Invalid enabled suggestion settings return `reply_suggestion_unavailable`
503, without exposing configuration details or pretending the suggestion was
simply not useful.

1. The agent must exist and the cluster switch must be on. Explicit publication
   candidates or an open Ask also allow drafting while the agent is working.
2. `read_conversation_items` reads the checkpoint and the shared timeline renderer turns it
   into items. The excerpt is the newest human message (`user`) and the
   user-facing text (`user_facing=True`) of the last turn (everything after the newest inbound), cut to
   `reply_suggestion_max_input_tokens`. The user's message has the budget's first claim:
   a long agent turn cannot evict the message the suggestion answers, and whichever part
   must be cut keeps its newest words. `excerpt.py`'s `is_human_source` mirrors
   `inboundKind` in `ui/web/src/components/timeline/model/runs.ts` (the `user` source); keep the pair in sync.
3. With explicit candidates or an open Ask, draft directly. Otherwise gate: `decide(reply_suggestion_gate_model, ...)` asks one `YesNo`, "does the agent's
   last turn leave the user something to answer or decide?". Below
   `reply_suggestion_gate_threshold` the answer is `not_useful`. This judges whether the
   user owes the agent an answer, approval or choice: a progress report, a wait on another
   agent or a running job, or a finished turn does not qualify. A suggestion the user has
   no reason to send is worse than no suggestion.
4. Draft: `reply_suggestion_model` with reasoning off (DeepSeek defaults to maximum
   effort, which makes a one-line draft run for tens of seconds). The fixed instruction
   is the system message, first in the request, so the provider's prompt cache covers it.
   One native structured-output call submits the `DraftReplies` schema through
   `with_structured_output(method="json_schema", strict=True, include_raw=True)`, returning
   an object containing `suggestions`. The prompt specifies the task, not a JSON format. The instruction asks for one reply
   when the user's next move is obvious, more only when the conversation really offers a
   choice, and never more than `reply_suggestion_max_candidates` (default three, the
   ceiling for a genuine choice). It also asks the first reply to a go/no-go or approval
   question to be the shortest natural answer the user would send ("go" / "not yet"),
   not a sentence. A response with more candidates than the bound is rejected as
   `invalid_generation`, never truncated: the bound is a contract, not a hint.
   The default DeepSeek provider uses its Responses endpoint for this operation because
   its Anthropic-compatible endpoint supports only `output_config.effort`. The configured
   model, key, reasoning effort, timeout and output cap are preserved; ordinary agent chat
   retains the Anthropic transport. There is no plain-text or alternate-model fallback.
   The client retains the raw message for usage accounting and rejects unfinished or
   unparsable output. Pydantic validates the parsed object, rejecting missing or additional
   fields, duplicate replies, empty arrays or strings, and candidates over 500 characters
   as `invalid_generation`. Invalid candidates are rejected as a whole, never partially
   salvaged or truncated.
5. Usage: `llm_usage` rows with `usage_kind` `reply_suggestion_gate` and `reply_suggestion`,
   both attributed to the agent (`for_agent_id`).

A failed gate or draft is logged as a warning (`reply_suggestion_gate_failed`,
`reply_suggestion_draft_failed`) and answered as above; failures are not cached.
A gate or drafting model whose provider key is missing (`MissingProviderKeyError`, or the
`DecisionKeyMissingError` the gate wraps it in) is a standing misconfiguration and degrades the
same way (`gate_failed`, `generation_failed`). It warns `reply_suggestion_model_key_missing`
once per model and stage every five minutes (`cooldown.py`; `suppressed_repeats` counts the
hidden repeats) instead of once per page open. Memory recall that is unavailable never fails the
request: the draft proceeds with a note saying no memory was read.
Completed results (a draft or `not_useful`) are cached in process by agent and the
combined bounded input identity (including feedback and recalled Memory), so several tabs share one generation.

The route races the work against `request.is_disconnected()` and cancels it when the client
leaves, which stops the in-flight model call.
The disconnect watcher also observes work completion: Starlette's anyio cancel
scope can absorb cancellation during its disconnect poll, so cancellation alone
must not leave the watcher running after failed work ends.

## Configuration

Cluster settings in `LmSettings`: `reply_suggestion_enabled`, `reply_suggestion_model`,
`reply_suggestion_gate_model`, `reply_suggestion_gate_threshold`,
`reply_suggestion_max_input_tokens`, `reply_suggestion_max_candidates`. Each request builds a
`ReplySuggestionPolicy` (plain values) from the gateway's own configuration owner, so a changed
value shows in the next request. The per-user `behavior.replySuggestions` preference is
separate. The judgments (what is refused before the conversation is read, whether the models fit
their roles, whether the gate passes, whether a draft is usable) are pure functions in `plan.py`;
`service.py` reads the store and makes the two model calls, which arrive as its required
`decide` and `draft_model`. After the request
passes the enabled, idle and excerpt checks, the draft model must be a registered
chat model and the gate model a registered decision model
(see [Decision Models](../../../../base/lm/docs/decision-models.md)). Validation runs before cache lookup:
a changed invalid setting cannot replay a previously cached success. One catalog
value serves the gate, draft and usage calculation for that request. Disabled
suggestions and requests without usable agent text do not acquire the catalog.

Only classified provider failures degrade to `gate_failed` or `generation_failed`.
Unclassified programming/configuration errors remain errors. The native draft
must be complete JSON before its parsed result is accepted; LangChain's parser
can repair truncated JSON, which must not turn an unfinished reply into success.
The per-call timeouts bound an enhancement whose late result is no longer useful.

Code: `gateway/agents/reply_suggestion/` (`router.py`, `service.py`, `plan.py`, `cache.py`,
`cooldown.py`, `excerpt.py`, `configuration.py`).

## Verification scope

What the unit, factory and live-probe evidence covers — and the boundaries it does not establish — is owned by [Reply suggestion verification](verification.md).
