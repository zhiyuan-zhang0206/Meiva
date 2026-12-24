# LLM Usage

`log_usage_from_message()` accounts for one completed chat model call: it prices the call, gives it
to the catalog's `recorder`, and writes one `llm_usage` line to the process log.
[Decision calls](../../../base/lm/decision/docs/decision-models.md) do the same through
`log_decision_usage()`. The ledger those calls end in is `host_llm_usage_ledger` in the Agent's
`agent.db`, which the Host owns.

## From a finished call to the ledger

A call is booked when it finishes, not when its turn ends: a turn can be compacted, interrupted or
killed, and its messages then no longer show what it paid for
([decision](../../../docs/decisions/llm/2026-12-23-model-calls-are-booked-when-they-finish.md)).
`ModelCatalog.recording(recorder)` returns the catalog whose chat and decision calls all reach the
[recorder](../../../base/lm/usage/recording.py) as a priced `CallUsage` with its own `call_id`. Each process binds its own:

| Process | Calls | How they reach the Host |
| --- | --- | --- |
| Session | the graph's steps, compaction summaries, skill recall | the [call journal](../../storage/call_journal.py), then the live event `ModelCallFinished` |
| `--sdk-model` | `understand`, `web.fetch` | the Host SDK operation `record_model_call`, which names the Agent from the calling process |
| the Host | skill recall for an external harness's input | no report: the Host books them once the recall is over |

The Host books each report at once, and books the journaled calls again whenever it rereads the
records of their inputs: when a session opens or ends, and at startup for an Agent with an unsettled turn. The ledger keeps one
row per `call_id`, so a call that arrives twice counts once.

Not booked:

- A call cancelled before the provider reported its usage.
- `understand` and `web.fetch` in a process without a Host SDK socket, or while the Host does not
  answer. In a schedule script there is no Agent whose ledger could take them.
- The memory search service's embeddings and rerank decisions. It serves the whole machine, not one Agent.

## External CLIs

Claude Code, Codex and Antigravity write every call to their session record. The Host reads the calls
from there ([`recorded_calls.py`](../../../meiva_meta_harness/agent_host/invocation/provider/recorded_calls.py))
and books them without looking at turns
([decision](../../../docs/decisions/llm/2026-12-23-external-calls-are-booked-from-the-record.md)):
after each context report while a turn runs, after a turn ends in any way, when a session closes, and for
every known session at startup.

| CLI | One call is | `call_id` | Sub-agents |
| --- | --- | --- | --- |
| Claude Code | one message id; the row with the most output tokens | `claude:<session>:<message id>` | files under `<session>/subagents/` |
| Codex | one `token_usage_record`, compactions included | `codex:<thread>:<response id>` | the threads that `SubAgentActivity` names |
| Antigravity | one `PLANNER_RESPONSE` row, or a `CHECKPOINT` row with tokens (a compaction) | `agy:<conversation>:<row offset>` | the conversations in `.system_generated/subagents/` |

A resumed or forked Claude Code session can repeat messages of the earlier one under its own session
id. A message id that the Agent's ledger has under another session is not booked again.

Not recorded, so not booked: the call with which Claude Code summarizes a conversation, and the final
output count of some sub-agent messages (seen with 2.1.299), whose booked output is then too low.
The sessions an Agent had under its previous CLI are not read after it switches.

Sessions that a person's own client runs are read the same way, after each batch of events from the
[External Bridge](../../../meiva_meta_harness/external_bridge/README.md).

## Direct callers

`build_chat_model(...)` meters its own calls: `metering.py` attaches one LangChain callback handler to
the built model, and every completed provider call (`invoke`, `ainvoke`, `stream`, `astream`,
`batch`) is accounted with `usage_kind="direct"`.

Exactly one layer accounts for a call. The factory does by default. A caller that accounts for the
call itself, with its own `usage_kind`, `source` or agent id, builds with `meter=False`, or strips the
meter from an injected build with `unmeter(model)`. The meter also stamps
`msg.additional_kwargs["meiva_usage"]`, and `log_usage_from_message` refuses a message that already
carries the stamp, so the same response cannot be booked twice.

## The log line

- `usage_kind` distinguishes agent, chat, direct and compaction calls. `source` labels shared callers:
  `web.fetch`, `understand` for text, and `understand.<type>` (`image`, `pdf`, `audio` or `video`, the
  richest type of the content) for media.
- `attribution` says how the line's agent identity was established: `caller` (the emitter supplied
  `for_agent_id`), `process` (the agent the exec child bound, `base.telemetry.bind_process_agent`), or
  `unattributed`. The ledger does not read it: the Host knows whose session or process it booked for.
- `log_usage_from_message(..., stamp_message=True)` also writes the figures to
  `msg.additional_kwargs["meiva_usage"]`: one `quote`, one dict, two destinations.

## Counts and prices

- The price is the one in force when the call was made. A booked cost is never recomputed.
- Cache fields are absent when a provider supplies no cache metering. A reported `cache_read=0` is a
  measured miss; absence is N/A, never an inferred miss.
- Cache-write counts (`cache_write_5m`, `cache_write_1h`, `cache_write_30m`) are included in `in_total`,
  so they are deducted from ordinary input and priced once.
- What a provider reports about a call never raises. A call it reported nothing about, or whose counts
  are missing, malformed or contradict each other, is booked with no counts and no cost. `usage_of()` is
  the one reader of a reply's usage, for prices and for context occupancy alike
  ([decision](../../../docs/decisions/llm/2026-12-24-pricing-answers-instead-of-raising.md)).
- For a requested Fast ID, `usage_model()` reads the provider's actual service receipt before pricing:
  OpenAI `fast` / legacy `priority` and Claude `fast` keep the Fast ID; OpenAI `default` / Claude
  `standard` select the base ID. A missing or unknown receipt leaves the call unpriced
  instead of inventing a premium charge. `model` records the served ID and `requested_model` the selected one.
- Cache and reasoning counts include LangChain's tier-prefixed detail keys, such as
  `priority_cache_read` and `priority_reasoning`.
- An unpriced call's log line carries `unpriced=1` and `unpriced_cause`, and one
  `llm_usage_unpriced` warning gives the model, the cause, the detail and the reported usage. The
  Inspector counts it as unpriced. See
  [Cache-write pricing](../../../base/lm/pricing/docs/cache-writes.md).

Key deps: [Language Model Provider Layer](../../docs/lm/lm/lm.md) and
[LLM Billing Catalog](../../../base/lm/pricing/docs/pricing.md).
