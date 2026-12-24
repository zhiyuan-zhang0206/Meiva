# Ask once when the user saw nothing

## Context

[Prefix visibility](2026-12-18-prefix-is-the-only-delivery.md) makes marked text the way an Agent
reaches the user, and the Host asked again only when the closing text had no valid marker. Current
Claude models return text between two tool calls that is longer than a sentence or two as a
[rewritten summary](https://platform.claude.com/docs/en/build-with-claude/thinking/progress-updates/reference)
in a `thinking` block, without the original words or their marker. An Agent that answered there
believed it had replied and closed the turn with validly hidden text. The user saw nothing, and no
check noticed.

## Decision

When a user message started a completed turn, the user saw nothing from it and no turn follows, the
Host asks the Agent once to send the answer. It decides this between two turns, in the catch-up of
the timeline: only then is it known that no later turn runs or stands in the record. A visible text and a question each count as seen.
The request comes from the system, so the turn that answers it is never asked again. The text
allows silence when the user wanted no reply.

Only a user who wrote something waits for an answer: a message, or a question answered with words. An
answer that only picks options or skips asks for nothing back, so its inbox row is marked with
`"awaits_reply": false` and the Host does not ask. A command such as `/compact` is no message at all.

A closing text without a valid marker is asked for even when the user saw an earlier text or question
of the turn. Its form is wrong, so what it says is likely lost. Only the check of a validly hidden
closing text looks at what else the user saw. A user who writes into a turn that a peer started waits
for an answer like any other.

The Host asks only about a message that it received after its own process began. So the first start
after an update asks nothing about old turns, and there is no state to keep. Two edges are accepted. A
message received before a restart and answered after it is not asked about. An Agent that has just
moved from another machine can be asked once about a message that machine received after this process
began.

The check replaces the Meiva Harness's own correction inside the turn. One rule in the Host
serves all four harnesses.

## Alternatives rejected

- **Show the summary as the reply.** Those are not the Agent's words, and it may have marked them
  as hidden.
- **Label the summaries in the timeline.** With `--thinking-display summarized`, only an opaque
  signature tells them from reasoning.
- **Keep the correction in the Meiva Harness as well.** An Agent could then be asked twice about
  one turn.

## Consequences

An Agent that hides its whole answer to a user costs one more short turn. The
`reply_visibility` rows in `host_inbox` count how often this happens, and their text tells an unmarked
reply from an invisible one. The Host also writes a warning to its log. It names the number of texts
in the turn that Claude returned as a summary, to judge whether Agents need a tool that sends a
message during a turn. That number is read from an undocumented signature and nothing else depends on
it. An answer lost in the middle of a turn that also shows the user something else is not noticed.
