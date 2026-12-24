# Pricing answers "unpriced" instead of raising

## Context

A reply was priced before it was saved, and pricing raised on figures it could not accept: a cache read
larger than the input, a cache-write total that disagreed with its lifetimes, a Fast call without a service
receipt. The exception left through the model call, so a paid answer or compaction summary was lost over
its own bookkeeping. The same edge ran elsewhere: one bad record kept a whole external CLI session out of
the ledger on every reread, a decision without a token count was dropped, and an unreadable usage
block discarded a batch of embeddings. The direct-call meter had its own catch-all; the others had none.

## Decision

- `quote()` returns `CostQuote | Unpriced`. `Unpriced` holds a cause and a detail, so the type checker makes
  each caller handle a call without a cost.
- The readers of provider usage (`reported_usage`, `cache_write_tokens`, `usage_model`,
  `billed_input_tokens`) return `Unpriced` too. They keep every count they could read.
- An unpriced call is booked with those counts and no cost, counted as unpriced in the Inspector, and
  logged once as `llm_usage_unpriced` with the figures. It is never booked as $0.
- Embedding usage is a field of the result. No callback runs between the response and the vectors.
- Faults that are not reported figures still raise: a malformed archive, a naive instant, a bad answer.

## Alternatives rejected

- **Catch exceptions around each accounting call.** Every new caller has to remember it, a real defect in the
  accounting code is hidden with the bad figures, and the call vanishes from the ledger.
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
