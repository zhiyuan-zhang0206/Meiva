# Standing context in Meiva Harness

A context window opens with what Meiva Harness says about itself, followed by what the
Multi-Harness Runtime (MMHR) says about everything else.

## Meiva Harness's own head

`init_context` (`_init_context.py`) lays down the system prompt and two notes whenever `messages` is
empty: an Agent's first wake, and after every compaction, which parks its summary in
`state.context_reset` and routes back here. An intact history passes through unchanged; a parked tail
that finds one is dropped with a warning.

`meiva_harness/input_composer/prompt/context_notes.py:FRAMEWORK_NOTES`, in reading order:

- **Execution timeout**: the wall-clock limit of one `execute_code` call.
- **Skipped SDK-expand entries**: the entries of `sdk_expand_in_system_prompt` that the SDK reference
  could not carry, and why. An entry disabled by `MEIVA_SDK_DISABLE` is left out on purpose, and so is
  a first segment this process does not serve, which looks the same as a feature that is not enabled.

After a compaction the Agent's unanswered questions follow the summary, read from the Host.

An eval without a Host gets the system prompt alone.

## What MMHR adds

The memory indexes, inherited memory, timezone, Agent id, working rules, preloaded and project skills,
the handoff after a harness switch, and Recall all arrive with the input
([Standing context and Recall](../../../../../meiva_meta_harness/docs/agents/harness/recall.md)). On the
wire they are the `blocks` of a `HarnessInput`, next to its `prompt`. `claim` turns them into one
message in front of the chat (`InboundKind.CONTEXT`). They have no inbox row and settle nothing.

**A compaction inside a turn.** The process reports `ContextCompacted` and MMHR answers by steering the
standing context into the same turn. The next claim waits for it, at most
`meiva_harness/process.py:STANDING_CONTEXT_WAIT_S`, so the model does not go on without it. An
interrupt ends the wait. When nothing arrives, the turn goes on and the next input carries it.

**A note without a message** never starts or extends a turn. One that arrives as the turn ends is
reported as `InputLost`, and MMHR sends it again with the next input.

**A reopened session** reports in `SessionStarted.standing_context` whether the window in its last
checkpoint still holds what MMHR said.

## Entry points

- `meiva_harness/agent/graph/_init_context.py`: the node that lays down the head
- `meiva_harness/input_composer/prompt/context_notes.py`: the two notes
- `meiva_harness/process.py:_Command.take`: which inputs a claim gets, and the wait

See also [Context Window](../context-window/context-window.md) and
[System Prompt](../system-prompt/system-prompt.md).
