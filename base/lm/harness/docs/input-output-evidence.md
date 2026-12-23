# Durable input and output evidence

A managed session's event stream reports live activity and wakes record projection. The durable
provider transcript, or the final Meiva Harness checkpoint, establishes which inputs the turn
took and what it produced. [Managed harness sessions](host-turn.md) describes the host's lifecycle
and projection.

The projector reads only complete record rows. Claude names input through user row UUIDs,
merged send UUIDs and queued-command attachments. Codex ties the native user item and terminal to
a validated parent turn in the named rollout. Antigravity joins native transcript rows to its
input-link ledger and identifies autonomous replies by their notice and completed planner span.
Meiva Harness uses consumed inbox membership in a final checkpoint seal.

Record scans use the same canonical identity for live and startup projection. A closed turn
replayed under its identity retains its original publication and position. An unreadable or
ambiguous span records a gap that names the inputs it covers
([decision](../../../../docs/decisions/runtime/processes/2026-12-23-a-gap-holds-only-the-inputs-it-names.md)).
