# A whole reply is kept without usage

## Context

A streamed reply with a normal terminal reason but no usage report was refused as a corrupt stream, and
the paid answer was lost. Chat Completions providers send usage in its own chunk after the one that carries
`finish_reason`, and the SDK documents that an interrupted stream may lack it. The Responses and Gemini SDKs
type usage as optional. Anthropic sends it in the same event as the stop reason. The check also protected the
context budget, which reads the newest reply's input tokens.

## Decision

- The terminal reason alone says whether a reply is whole. Without one, the stream is still corrupt.
- A declared tool call whose arguments cannot be parsed makes the reply corrupt, with or without usage. The
  Responses API ends such a reply as completed, so the terminal reason does not show it.
- A whole reply without usage is kept and its call is booked unpriced (`no_usage`).
- A finished stream is booked before it is validated, by one function that both the turn and the compaction
  summary use. The provider charged for a truncated or corrupt reply too.
- A corrupt or truncated reply is not requested again. It costs one call, the turn fails, and the user is told
  that the model gave no complete answer.

## Alternatives rejected

- **Book inside the error path.** Each caller would need its own handler, and a new caller could forget it.
- **Ask again after an unparseable tool call.** The same request tends to fail the same way, and each try is paid.

## Consequences

- Usage totals include replies the user never saw.
- A stream that stalls or loses its connection has no finished reply and is still not booked.
