# A whole reply is kept without usage

## Context

A streamed reply with a normal terminal reason but no `usage_metadata` was refused as a corrupt stream, and
the paid answer was lost. Chat Completions providers send usage in its own chunk after the one that carries
`finish_reason`, and the SDK documents that an interrupted stream may lack it. The Responses and Gemini SDKs
type usage as optional. Anthropic sends it in the same event as the stop reason. The check also protected the
context budget, which reads the newest reply's input tokens.

## Decision

- The terminal reason alone says whether a reply is whole. Without one, the stream is still corrupt.
- A declared tool call whose arguments cannot be parsed makes the reply corrupt, with or without usage. The
  Responses API ends such a reply as completed, so the terminal reason does not show it.
- A whole reply without usage is kept and its call is booked unpriced (`no_usage`).
- The occupancy is what the newest reply's call read. Without that reading it is the last reading's input
  and output plus the existing token estimate of what was added before the newest reply.
- A window without any reading is estimated with the same estimator, which replaces chars/4.

## Alternatives rejected

- **Keep the last reading as it is.** A provider that stops sending usage would freeze the occupancy, and
  compaction would never fire.
- **Estimate the whole window whenever a reading is missing.** The last reading covers the system prompt, tools
  and images, which the estimate cannot see.

## Consequences

- Images added between two readings count as zero until the next reading.
- The first reading after a compaction changes for windows with CJK text (higher) or image data (lower).
