# Compaction replacement

## Summary request prefix

Preserving the request prefix preserves its cache opportunity. Forced summarization cannot execute ordinary tools, so it receives the same summary contract even when the standing SDK reference omits `self`. The existing system prompt is reused for this request; `init_context` establishes the next standing head after replacement.

## Clean replacement

Every applied compact clears the entire messages channel and parks its summary behind a newly established standing head through INIT_CONTEXT. Claim defers co-batched chats to pending. In Hosted Meiva Harness, the Host publishes the compact checkpoint and returns those exact chat attempts to pending in one database transaction. The graph waits for that commit before advancing. Hosted Meiva Harness retains the exact prior attempt verdicts for the final seal, including those whose messages the compaction removes.

Framework lifecycle markers may follow the summary. RemoveMessage operations are channel instructions, not summary content. History dumps are taken before the wipe and their notes go only into the fresh tail: inserting a note inside an AI/tool pair would break provider message ordering. Both paths stamp the summary message type and, when present, the live compact run id so timeline readers can join it to the running operation.

## After a compact request

Nobody waits for an answer to `/compact`, so the model is asked for the summary and for nothing else. The claim lays down the new window and idles the agent (`_decide.py:_compact_outcome`); the next message opens it, behind the standing context MMHR puts in front of that message. The same holds when the request failed, when there was no conversation to compact, and when the agent's last process died inside a turn. In the first two cases the window stays as it was and the Host is told why (`CompactionFailed`). A compaction inside a turn, automatic or through `meiva.self.compact`, goes on with the turn.

The session reports the new window's occupancy with the command's completion. No provider call has read that window yet, so the reading is an estimate (`messages/occupancy.py:context_occupancy`).

## Unanswered questions after a compaction

Auto compaction, a compaction request and a summary the agent wrote all rebuild the context through `init_context` with the summary parked in the reset tail (`build_compact_transition`). That node appends, after the tail, one system note listing the agent's open questions with their content and options, read from `agent_questions` for that agent only (`meiva_harness/agent/graph/_init_context.py:_open_questions_note`): the agent need not have kept them in its summary, answered and closed ones are absent. A first context, a restart and a context without a summary show nothing. If the database read fails the list is left out and a warning is logged (`read_agent_open_questions`). A local Meiva Harness host supplies the corresponding reader from its own authority; a failure in that reader fails the new window explicitly.

## Compact failure boundary

The summary call streams (`meiva_harness/agent/graph/llm_stream/stream.py:stream_message`) under the stall rules of a turn's llm node: the agent's or model's TTFT and inter-chunk bounds and the stream total ceiling. A model that keeps emitting is never cut by a wall-clock total of the call, and a stall fails at once without a repeat, since the same request would stall again. Both paths go through `summarize_with_retries`, which retries only what warrants another identical request (`compaction_retryable`: an empty summary, a transient provider error) within the attempt bound; the automatic path also retries a summary shorter than `COMPACT_MIN_SUMMARY_CHARS`.

Automatic compaction raises CompactionFailedError on exhaustion, without replacing history, and the aborted turn leaves a `compact_failed` system note (with the reason) in the history; programming failures escape immediately. A compact request (`/compact`) does not raise: the claim records the failure as a `compact_failed` system note (the reason, with the failure's type) and closes the live run as a failure, and the chats claimed in the same batch are delivered as usual. A batch with nothing but that note idles the agent, with its history intact. A request that fails supersedes nothing: an earlier summary of the same batch is still applied and its run still ends as a success. Only model-call failures (`compaction_failure`) become a note; any other exception is a programming error and propagates after the live run is closed as a failure. Cancellation wins over a pending compact in claim and closes its live run as replaced.

`CompactionFailedError` is a turn-abort signal, not a process-death instruction: it leaves the graph, the host settles the turn through its turn-failure path (`TurnFaulted`), and the agent idles for its next inbound with its history intact. An interrupted automatic request leaves the pending command for claim without a version bump or replacement. Audit and history-dump failures are reported without aborting an otherwise successful compaction; failure must not strand a live run without its terminal signal.

## Retained boundary checkpoints

The full pre-compaction snapshot remains recoverable. A running Meiva Harness can rebuild
the model window from the last standing context it has received. This keeps the first claim
independent of stdout consumption. The Host can offer a newer snapshot when it observes the
compaction. Identical snapshots leave the existing prefix intact.

Record replay follows the committed turn's checkpoint ancestry across compactions. For
`meiva.self.compact`, the checkpoint write that clears the window also retains the
tool result that completed the reset. The full turn can therefore be replayed from SQLite
even when the Host missed the live timeline.
