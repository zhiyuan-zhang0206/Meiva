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
- **No SDK sees usage.** Each call runs on a client derived for it, which shares the model's connections.
  Where that client hands over decoded JSON, `usage_frames.py` takes out the usage and the service receipt and
  passes on the rest. It joins the parts as the protocol means them (Anthropic's start and delta, the last
  report of the others), reads them once, and `BilledChat` keeps the reading on the reply. LangChain's
  `usage_metadata` stays empty and nothing reads it. A malformed reply still fails.
- Only the final report counts, with the service receipt beside it. If more of the reply follows a report, or a
  Fast call's final receipt is absent or malformed, the call is unpriced: earlier frames are not evidence of
  what was billed.
- The input and the output count must each be given. The provider's total is not read, because vendors differ
  in what it includes. What else a protocol may leave out is listed in `usage_frames.py` with its evidence.
- The occupancy is the newest reading, plus an estimate of what was added since when later replies have none.
  A window without any reading is estimated whole, with the estimator the timeline uses. It replaces chars/4,
  which saw a quarter to a third of a Chinese history and would have let it pass the 40% compaction threshold.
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
- **Check the report and pass a marker to the SDK when it is bad.** Tried first. Each SDK and LangChain
  converts more than the counts (a null cache lifetime, a list as service tier), and Gemini's cumulative
  subtraction can cancel a marker. Every such detail needed its own patch.
- **Collect usage in a context variable.** It is module state that every call would share; a client per call
  names its collector.
- **Change the shared SDK clients in place.** Calls that run side by side would mix their usage.
- **Keep the counts that could be read.** Then every reader has to ask which ones those are.
- **Return `None` for no price.** It drops the reason, and `None` already read as zero in one caller.
- **Clamp the figures until they fit.** That invents a cost nobody reported.

## Consequences

- A chat call without a usage report that reaches accounting is now booked as unpriced; before, it left no trace.
- Replies stored before this change have no reading. Until the next reply the occupancy is the estimate.
- The ledger stores that a call is unpriced, not why. The reason is in the process log.
- A streamed reply without any usage is still refused as a corrupt stream before accounting: the context
  budget needs that reading, so accepting such a reply is a separate decision.
- A local decision service still has to send its `usage` object, because the object also says whether the
  service truncated the input.

Superseded in part: a streamed reply without usage is now kept, see
[A whole reply is kept without usage](2026-12-24-a-whole-reply-is-kept-without-usage.md).
