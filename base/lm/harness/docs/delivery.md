# Harness delivery: inputs, acknowledgements, turns

The adapters (Claude Code, Codex, Antigravity) share one input and event contract. An input is
handed over with `deliver()`; everything that happens to it comes back as an event. The decision and
its evidence are in
[External harness delivery](../../../../docs/decisions/agents/graph/2026-11-11-harness-delivery-two-acks.md).

## The input

`HarnessInput(key, blocks)` (`delivery/inputs.py`). `key` is the caller's own id and names the
input in every later event. `blocks` is an ordered sequence of `TextBlock(text)`,
`ImageBlock(mime_type, data_base64)`, `AudioBlock(mime_type, data_base64, uri=None)`,
`VideoBlock(mime_type, data_base64, uri=None)`, and `FileBlock(mime_type, data_base64, uri=None)`
(`application/pdf`); a wake's messages are one input, a text block per message with
that message's attachments right behind it, the synthetic hints first and the hook note last.
`HarnessInput.of(key, text, images)` is the single-message shape (one text block, then the images). The
type, optional URI, and base64 are validated when the value is built, and a batch must have unique keys.
`HarnessInput.text` (the text blocks joined by a blank line) and `.images` are the flattened views.
What rides in front of the first message (the standing context, the handoff) is part of the first
text block. Claude Code takes the blocks as the `content` of one user message
(a single text block is sent as a plain string), Codex as the items of one `input` array; both were
recorded accepting several text blocks and alternating images with the echo (`uuid` / `clientId`)
arriving as usual, and both raise `TypeError` on non-image media blocks (`audio`, `video`, `file`).
Antigravity sends the blocks in a single ACP `session/prompt` for both new turns and steers,
negotiating `image`, `audio`, and `embeddedContext` (`video` and `application/pdf` use embedded
`resource` blocks) from `initialize` `promptCapabilities`. It prepares the
caller's opening text just before submitting the prompt, after any wait for
timer retirement and `session/load`. This lets the input carry work lost while
it was waiting, under the same acknowledgement contract.

The graph obtains inline images from the message's `image_url` blocks and bounds them to 5 MB
per image (Anthropic's per-image limit) and 15 MB of raw bytes per input (about 20 MB base64,
Gemini's inline request limit). A row with all images delivered inline omits the redundant
image-path note. A row with a missing or oversize image keeps the fallback paths.

`deliver(inputs)` returns when the batch has been handed to the foreground, in order. It never
returns "did it work": a refusal is an `InputRejected` event, a protocol failure raises. Whether an
input joins the running turn or starts one is the adapter's choice. The graph delivers with `deliver()`
and reads `subscribe()`; there is no per-input call that answers "arrived".

A batch can settle in part: the inputs the harness refused or lost go back to the queue and are handed over again, so the
timeline shows them after any later input of the same batch that did enter the context; which order the model sees
is the harness's decision and is not repaired. The handoff or compaction reminder that rides a batch's first input
counts as delivered only when that input is in the context, and is attached again to a refused or lost one.

## ARP delivery events

Every event carries the process `generation`: 1 for the first process a session object starts,
and one more each time that session object starts another process. The count is in memory only,
not in the session record: a new session starts its first process at 1, and old pipe frames cannot
arrive at it. An adapter drops a frame from an older process, and the graph's `Foreground` drops
one that arrives after a later generation began.

| Event | Meaning |
|---|---|
| `InputReceived(key, signal)` | ACK 1: the harness has it. `AckSignal.STRONG` is a protocol receipt; `WEAK` is only that the write or HTTP call succeeded. |
| `InputInContext(key, turn_id)` | ACK 2: the model can see it, attributed to a turn. |
| `InputRejected(key, reason)` | The harness refused it (Codex `no active turn to steer`); it can go back to the queue. |
| `InputLost(key)` | The turn ended with no completion event for it (Codex). Safe to hand over again. |
| `TurnStarted(turn_id, origin, keys, cause, detail)` | A turn began. `origin=INPUT` names the keys that caused it. `origin=HARNESS` is a turn the CLI began on its own; `cause` is `QUEUED_INPUT_REVIVED`, `BACKGROUND_TASK`, `SCHEDULED_WAKE` or `UNKNOWN`. |
| `TurnCompleted(turn_id, ..., generation)` | The turn ended; exactly one per turn. |
| `InterruptConfirmed(turn_id)` | The harness reported the turn interrupted. |

A turn ending does not settle an input: only `InputInContext`, `InputRejected` or `InputLost` does.

The order of events is the order of the timeline: the host puts a message at the end when its
`InputInContext` arrives. A harness emits it before any output the input led to, and after the
output that came before an input that joined a running turn.
A harness-started turn is a first-class turn: its text, tools and end are attributed to it, never to
a neighbouring turn, and an input delivered meanwhile is handed to that turn or refused, never started beside it.

## Shared pieces

- `delivery/ledger.py` — `DeliveryLedger`, a pure value: key phases (they only move forward, and a
  repeated fact is silent), the provider-turn-name to local-turn-id table, exactly-once turn end,
  and the generation. Each transition returns the next ledger and the events it announces.
- `base_session.py` — owns the ledger, applies steps, and gates
  provides `_idle()` (no running turn of ours, no harness-started turn, no hold), the gate only the Codex
  adapter uses to start a turn of ours (`_deliver_one`: steer when a turn runs, else `turn/start` when idle,
  else refuse). Claude's `deliver()` writes every input to the CLI at once, whatever its turn state, and the
  echo says what became of it; Antigravity attaches new prompt requests to the current foreground turn when one is active.
- Adapters only translate protocol frames to ledger calls.

## Record-read agents (Claude Code, Codex)

For a Claude Code or Codex agent whose timeline is read from the CLI's own record, an input is settled as above, by the stream's
acknowledgements; the host recovers after a crash from its own turn store and the provider record. Only the inbox row is set `done`, and no
timeline entry is written. See [transcript projection](transcript-projection.md) and
[harness turn](../../../../meiva_harness/agent/graph/docs/harness-turn.md).

## Crash recovery

After a crash the live acknowledgements are gone. The adapter session contract has no `reconcile` or
`adopt` operation: the host reconciles its own turn receipts against the provider record (the
Claude, Codex and Antigravity record readers) and only an input proven absent may be delivered again.
Claude Code de-duplicates by uuid, silently: a user message
whose uuid its session already holds is echoed and then dropped, with no turn and no result (observed on CLI
2.1.322, in one process and after `--resume`). An input that must reach the model again after it was in the
context therefore needs a key the harness has not seen; the delivery loop derives each batch key from
the owning agent UUID and its member inbox row ids (`meiva_meta_harness/agent_host/invocation/settlement/delivery_store.py:combined_input_key`).
The host's record readers use an injected home (`HOME/.claude`, `HOME/.codex`, `HOME` for Antigravity's
`.gemini` tree), and an environment without `HOME` fails fast rather than guessing.

## Per-adapter signals

| | ACK 1 | ACK 2 | Notes |
|---|---|---|---|
| Codex | `turn/steer` or `turn/start` response (strong) | `item/completed(userMessage, clientId)` | refusal and loss are events |
| Claude Code | the write (weak) | echo of our uuid (`replay-user-messages`) | an input that misses the turn becomes a turn of its own |
| Antigravity | ACP prompt write (weak) | user echo or a transcript row bound to the input (`meiva-inputs.jsonl`), or the latest non-cancelled prompt result for that input | the latest request owns the foreground boundary across steers |
