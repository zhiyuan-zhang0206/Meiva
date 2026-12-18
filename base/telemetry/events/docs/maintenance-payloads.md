# Maintenance and understanding event payload semantics

claude_auth_keepalive_round is one per machine every six hours: status is `ok`, `failed` or
`skipped`; reason names why a round did not succeed (`claude_not_found`, `not_logged_in`,
`login_expired`, `nonzero_exit`, `timeout`, `non_production`, `oauth_token_configured`) and
exit_code is the keepalive command's own. `expires_soon=true` with `login_expires_at` (ISO 8601)
marks a round whose interactive login ends within seven days, which no refresh can extend. The
command's output never enters the payload; the schedule log carries a masked stderr tail.
Production rounds also emit the scheduled slot and login expiry as Unix timestamps for
alerting. A zero expiry clears an older warning when the latest round has no expiry to
warn about or has already reported an expired login as a failure.

The remaining understanding events: an enqueue failure is best-effort (the next
trigger covers the same stretch); a queued chunk skipped without a node was
already described or had no conversation content; an upper-level grouping
failure leaves the level's open nodes ungrouped until the next threshold of new
nodes; a snapshot-lag event marks a compaction whose boundary wait timed out
(the closing chunk may find the snapshot short); and a failed call record is
reported while the node or group the call produced is kept.
