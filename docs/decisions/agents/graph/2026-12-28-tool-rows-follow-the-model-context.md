# Tool rows stand in the order of the model's context

## Context

A model message can make several tool calls at once. Its context then holds all of the calls first
and all of the outputs after them. The timeline showed `call 1, output 1, call 2, output 2`: a live
output row opened directly behind its call, and the rows of a settled turn were rearranged to match.
The user asked for the order that the model sees.

The records do not simply hold that order. Claude Code runs a call while the message is still
written, so an output is often recorded between two calls of one message (in 2,908 of the 4,028
messages with parallel calls in one developer's 400 latest records). Codex writes a call together
with its output when the call has ended.

## Decision

One rule places a call, for live rows and for records
([timeline](../../../../meiva_meta_harness/agent_host/history/docs/timeline/timeline.md)): it goes before the
outputs that stand last if their calls belong to the same model message, or if they still ran when
the call was made. The outputs follow in the order of the calls.

## Alternatives rejected

- **Keep the order of the record.** Claude Code and Codex turns would still alternate.
- **Open the output row when the result arrives.** No row would have to move. But the running
  output row is the only place that shows how long a tool has been running.
- **Hold the output rows until the model message ends.** Codex does not say when that is, and a long
  message would hide the state of the calls that already run.
- **Put outputs in the order in which they end.** This is the order in which some harnesses send
  them, but a running row would change its place when it ends.

## Consequences

- A call that is made while an earlier one of its message runs or has ended moves the output rows
  down by one place. Open pages receive the moved rows.
- An output no longer stands next to its call, so a reader needs the name of the tool on it.
- Codex names no model message. Its calls stand together only if they ran at the same time.
- Sessions attached through the Bridge follow the same rule. The Bridge does not import the Host, so
  the rule lives in `base/`. The Bridge says where each new item stands and which call an output
  belongs to; rows written before this keep their old order.
