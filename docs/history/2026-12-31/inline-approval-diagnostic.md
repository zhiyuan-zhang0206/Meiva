# Inline approval diagnostic

Reviewing approval cards alone can miss friction that moves into replies. The
self-evolution review now has an inline signal alongside the card counts.
Compute the signal on the host so fleet activity can correlate an answer with a
prompt without copying the assistant reply to the batch. Reviewers can use the
sample pointers to check whether policy or previous authorization justified
the ask. The same words can appear in both required and avoidable approvals,
so the rate is for review and carries no wake threshold.
