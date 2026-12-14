# Live Chat work block continuity

Chat groups consecutive background turns by the boundaries a reader can see.
An operator message or a public reply starts a new segment. Inbox IDs still
identify individual turns so the runtime can track their lifecycle while Chat
presents the work together.

For a merged block, the working clock starts at the earliest available work
start. The settled label uses the elapsed span through the latest recorded
work end. This keeps the live and settled displays on the same time basis and
excludes queued wakeups that have yet to start.

The Owner can supply display metadata for a sender while preserving its
principal. The browser can supplement that metadata with the Chat roster,
including for entries served by an older Owner. This keeps historical
messages readable during staggered rollout.
