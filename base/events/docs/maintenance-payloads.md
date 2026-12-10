# Maintenance and understanding event payload semantics

Daily reconciliation and PR-flow samplers emit absolute state: every run
re-emits its trailing window, so each numeric field becomes an OTLP
ObservableGauge — a counter or histogram would accrue across re-emissions — and
a field whose sample is missing stays absent rather than reporting zero.

appended_runs counts the ledger rows the reconciliation added (0 = the re-fire
no-op). One debt_sweep_daily event per claimed 06:30 cluster-time slot reports
scan_status as an explicit fact: the mechanical scan may fail without blocking
the clearing worker, so the failure is never implied away by the worker action.

claude_auth_keepalive_round is one per machine every six hours: status is `ok`, `failed` or
`skipped`; reason names why a round did not succeed (`claude_not_found`, `not_logged_in`,
`login_expired`, `nonzero_exit`, `timeout`, `non_production`, `oauth_token_configured`) and
exit_code is the keepalive command's own. `expires_soon=true` with `login_expires_at` (ISO 8601)
marks a round whose interactive login ends within seven days, which no refresh can extend. The
command's output never enters the payload; the schedule log carries a masked stderr tail.
Production rounds also emit the scheduled slot and login expiry as Unix timestamps for
alerting. A zero expiry clears an older warning when the latest round has no expiry to
warn about or has already reported an expired login as a failure.

plugin_collector_cycle reports `outcome="rate_limited"` for a cycle whose probe was answered with
HTTP 429, so a collector that is alive but throttled is distinguishable from a healthy one.

The remaining understanding events: an enqueue failure is best-effort (the next
trigger covers the same stretch); a queued chunk skipped without a node was
already described or had no conversation content; an upper-level grouping
failure leaves the level's open nodes ungrouped until the next threshold of new
nodes; a snapshot-lag event marks a compaction whose boundary wait timed out
(the closing chunk may find the snapshot short); and a failed call record is
reported while the node or group the call produced is kept.
