# Standing context returns inside the running turn

## Context

A compaction removes the standing context: the working rules, the memory index, the inherited notes.
The Host sent it again with the next input. A long turn can compact several times before anyone writes
to the Agent, so the Agent finished its work without its rules and its memory index.

[The Meta-Harness owns standing context and Recall](2026-12-22-mmh-owns-standing-context-and-recall.md)
gave every external harness the same context. This decision is about when it comes back.

## Decision

The Host steers the context into the turn that compacted, at the moment the harness can take it:

- **Codex: at the compaction.** It drains steered input before its next model call.
- **Claude Code: at the first tool call after the compaction.** It drains steered input when a tool
  returns. If the turn answers without another tool call, nothing is sent.
- **Antigravity: with the next input.** The Host learns of its compaction from the transcript, not from
  an event of the running turn.

What a turn did not take, the next input carries, as before.

A refresh is keyed by the first input of its turn, because that is how a provider record tells a note
from an input nobody sent. The key of the latest input is wrong as soon as a message joins the turn:
the Codex record then rejects the whole turn.

## Evidence

Real sessions through the Host's delivery loop, with an early compaction limit, showed:

- Codex: each refresh is in context shortly after its compaction, also with several compactions in
  one turn and with a message that joins the turn; the turn gives one reply and the inputs settle.
- Claude Code, refresh sent at the compaction, turn then answers: **the note opens a second turn and
  the Agent answers again**.
- Claude Code, refresh sent at the next tool call: in context right after the call, and a message
  that had joined earlier settles too.
- Claude Code, compaction followed directly by the answer: nothing is sent, no second turn, and the
  next input carries the context.

## Alternatives rejected

- **Send at the compaction for every harness.** Claude Code then answers twice (see Evidence).
- **Withdraw the note when the turn ends.** Claude Code starts the queued note right after its result,
  before the Host can answer it.
- **A `SessionStart` hook for Claude Code.** It would put the context in before the next model call. It
  is also a second way into the context, for one harness, with its own process and its own failures,
  and the Host would not see whether the text arrived.
- **Antigravity through its prompt queue.** Not tried with a real session. The next input is reliable.

## Consequences

- Between a compaction and the next tool result, Claude Code makes one model call without the context.
- If a tool returns before the note reaches Claude Code, the note waits for the following tool call. If
  none follows, it opens a turn of its own. Reading a small file leaves enough time.
