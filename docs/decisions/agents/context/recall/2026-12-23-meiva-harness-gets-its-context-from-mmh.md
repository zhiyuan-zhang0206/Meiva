# Meiva Harness gets its standing context from the Meta-Harness

## Context

[The Meta-Harness (MMH) owns standing context and Recall](2026-12-22-mmh-owns-standing-context-and-recall.md)
for Claude Code, Codex and Antigravity. Meiva Harness still wrote its own: a second copy of the working
rules and memory notes, its own Skill Recall and Memory Recall hooks, and three state channels to
remember what they had offered. Each rule had two texts that could drift apart, and the two Recalls
already followed different triggers.

## Decision

**Meiva Harness is one more harness behind `InputContext`.** MMH prepares the same text for it, in the
same order and under the same record of what the window has been offered. Its hooks, state channels,
memory feature and memory notes are deleted. It keeps what only it knows: its system prompt, the
capability index, the execution timeout and the unanswered questions after a compaction.

**MMH's text travels as `blocks` beside the `prompt`.** `HarnessInput` already carried blocks to the
other harnesses. The claimed message keeps its inbox row, its sender and its timestamp; the text in
front of it is a message of its own with no row, so it settles nothing.

**After a compaction inside a turn, the graph waits for MMH.** The process reports the compaction, MMH
steers the text into the turn, and the next claim waits up to five seconds for it. MMH only reads local
files to write it. If nothing comes, the turn goes on, and the next input carries it.

**A note never starts or extends a turn.** A claim that would end the turn takes no note without a
message. MMH is told it was lost and sends it with the next input. Otherwise the Agent would answer its
own standing context.

**A compact command asks the model for the summary and nothing else.** The graph used to go on to a
model call after `/compact`. No turn belonged to that call, so nobody saw its reply, and it could still
run code. MMH gives a window its context with an input or into a turn, and here there is neither. The
Agent now idles, and the next message opens the window with the context in front of it.

**The process says whether a resumed window still holds MMH's text.** It reads its last checkpoint and
reports the answer when the session starts. MMH then neither repeats the text nor leaves a window
without it, also for a window that an older version compacted.

## Alternatives rejected

- **Meiva Harness calls the Host for the text when it builds a window.** That is a second channel with
  its own failures, for one harness, and MMH would not know which input the text went with.
- **Text and prompt in one string.** The timeline shows a chat message to the user, and Meiva Harness
  expands `/commands` in it. Both need the message without what is in front of it.
- **Steer the text into a compact command as well.** It would give context to a model call that no one
  asked for.
- **Do not wait after a compaction.** The first model call after it would run without the working rules
  and the memory index. That call often decides what to do next.
- **Meiva Harness reports which skills the Agent has read**, as its hook did, so that they are not
  offered. No other harness can say this. One line about a skill already read is cheap.

## Consequences

- Meiva Harness needs MMH for its working rules and memory. An eval without a Host gets the system
  prompt alone, as before.
- A checkpoint written before this change still loads. Its `memory`, `skill_recall` and `skill_reads`
  values stay in it unread. The Agent gets the standing context once more with its next input, because
  the old notes are not MMH's.

Update (2026-12-30): [Native Meiva Harness duplex and durable recovery](../../../../history/2026-12-30/native-harness-duplex-and-durable-recovery.md)
replaced the five-second Host round trip with local snapshot reuse.
