# A tool carries replies during a turn

## Context

[Prefix visibility](2026-12-18-prefix-is-the-only-delivery.md) made marked text the only way a
managed Agent reaches the user. Since Claude Opus 5.5 and Sonnet 5.5, text between two tool calls
that is longer than a sentence or two no longer arrives as text. The API returns a
[rewritten summary](https://platform.claude.com/docs/en/build-with-claude/thinking/progress-updates/reference)
in a `thinking` block. The original words and their marker never reach the client, and no setting
returns them. The Agent believed it had answered, the user saw nothing, and no check noticed,
because the closing text was validly marked as hidden.

## Decision

- `meiva.ui.display_to_user` gives every managed Agent the operation that external agents already
  had over MCP. Both write the same publication row.
- When the Host settles a completed turn that a user message started, and the user saw nothing from
  it, it asks the Agent once to send the answer. A visible text, a message sent with the tool and a
  question each count as seen. The request comes from the system, so the turn that answers it is
  never asked again. The text allows silence when the user wanted no reply.
- That check replaces the Meiva Harness's own correction inside the turn. One rule at settlement
  serves all four harnesses.

## Alternatives rejected

- **Show the summary as the reply.** Those are not the Agent's words, and it may have marked them
  as hidden.
- **Label the summaries in the timeline.** With `--thinking-display summarized`, only an opaque
  signature tells them from reasoning. The `updates` display tells them apart but drops the
  reasoning summaries.
- **Claude Code's own `SendUserMessage` tool.** It serves one harness, and would need a second path
  into the timeline.
- **Keep the correction in the Meiva Harness as well.** An Agent could then be asked twice about
  one turn.

## Consequences

Marked text stays the normal reply, and the tool is for the middle of a turn. An Agent that hides
its whole answer to a user costs one more short turn. The `reply_not_shown` log event and the
`reply_visibility` inbox rows count how often this happens.
