# Pricing answers "unpriced" instead of raising

## Context

A reply was priced before it was saved, and pricing raised on figures it could not accept: a cache read
larger than the input, a cache-write total that disagreed with its lifetimes, a Fast call without a service
receipt. The exception left through the model call, so a paid answer or compaction summary was lost over
its own bookkeeping. The same edge ran elsewhere: one bad record kept a whole external CLI session out of
the ledger on every reread, a decision without a token count was dropped, and an unreadable usage
block discarded a batch of embeddings. The direct-call meter had its own catch-all; the others had none.

The provider SDKs convert usage in the same step as the reply. A wrong type raised there, after the reply
was complete, and an absent count became zero: a report with only a total was priced at $0. Readers
further on (context occupancy, the compaction anchor) each took the stored figures as they were.

## Decision

- `quote()` returns `CostQuote | Unpriced`. `Unpriced` holds a cause and a detail, so the type checker makes
  each caller handle a call without a cost.
- **One checked reading.** `read_usage()` (`base/lm/usage/reading.py`) turns what a report gives into a
  `UsageReading`, or an `Unpriced` when a count is missing, malformed or contradicted by another. A chat
  reply (`usage_of()`) and a CLI's record row both go through it. Prices, the ledger, context occupancy
  and the compaction anchor take the reading and check nothing themselves; without one, occupancy goes
  back to an earlier reading or an estimate.
- **Usage is kept apart from the reply where the SDK decodes it.** `usage_frames.py` replaces that one
  method on each SDK client (OpenAI, Anthropic, Gemini). It logs an unreadable report as it was sent
  (`llm_usage_unreadable`) and passes on a count that every SDK converts and no reader accepts. It is so
  far below zero that LangChain's adding of stream chunks cannot make it plausible. Only usage is
  touched, so a malformed reply still fails.
- The input and the output count must each be given. The provider's total is not judged, because vendors
  differ in what it includes; one that is no count is left out so that the SDK can convert the rest.
- A report is read whole or not at all. An unreadable one is booked with no counts, no cost and
  `priced = 0`, and logged once as `llm_usage_unpriced` with the report. It is never booked as $0.
- An external CLI's row without counts is replaced when its record can be read later. A row with counts
  and no price stays: past prices are not filled in, and the tool that did so is gone.
- The ledger writes each row on its own: one that SQLite cannot hold is logged and left out. A session
  whose call journal cannot be opened runs without it, and says so. Its checkpoints stay strict.
- Embedding usage is a field of the result. No callback runs between the response and the vectors.
- Faults that are not reported figures still raise: a malformed archive, a naive instant, a bad answer.

## Alternatives rejected

- **Catch exceptions around each accounting call.** Every new caller has to remember it, a real defect in the
  accounting code is hidden with the bad figures, and the call vanishes from the ledger.
- **Subclass each LangChain model to convert usage.** The Responses API and Gemini conversions are module
  functions, so this would copy their streaming loops.
- **Drop the unreadable report.** Gemini counts are cumulative over a stream; dropping the last one would
  price the call at an earlier, lower count.
- **Keep the counts that could be read.** Then every reader has to ask which ones those are.
- **Return `None` for no price.** It drops the reason, and `None` already read as zero in one caller.
- **Clamp the figures until they fit.** That invents a cost nobody reported.

## Consequences

- A chat call without usage metadata that reaches accounting is now booked as unpriced; before, it left no trace.
- The ledger stores that a call is unpriced, not why. The reason is in the process log.
- A streamed reply without any usage is still refused as a corrupt stream before accounting: the context
  budget needs that reading, so accepting such a reply is a separate decision.
- A local decision service still has to send its `usage` object, because the object also says whether the
  service truncated the input.

Superseded in part: a streamed reply without usage is now kept, see
[A whole reply is kept without usage](2026-12-24-a-whole-reply-is-kept-without-usage.md).
