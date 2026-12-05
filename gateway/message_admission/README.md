# Quote admission

Chat and keyed upload admission resolve V2 quotes by source key and optional
sequence in the destination agent's runtime stream. The gateway verifies the
selection against the resolved body and persists the excerpt with its source
identity.

Incoming drafts with a stable native message or inbox ID resolve against
committed checkpoint messages, including retained compact boundaries. The native
block coordinates use the same source parser as rendering. Drafts without a block number select block zero. The
current harness epoch uses the same effective timestamps as the timeline,
including the nearest earlier stamped message. An unstamped prefix carries
no evidence of membership in a later epoch. The timeline cursor and its configured history depth
do not select the source. The [checkpoint source budget](../../base/agents/history/docs/checkpoint-replay.md#quote-source-reads)
bounds searches through retained segments.

Record quotes carry a session-qualified identity in the existing
`source_message_id` field. The agent host uses the adapter's entry key at the exact
complete record offset, or the inbox row ID and its recorded input key. The same
identity is emitted in live and cold timeline items. Admission consumes an exact
source receipt whose activity state is checked against the agent's current status.
Display paging, rendering policy and intra-row display order have no role in
resolving a canonical quote. The [record admission budget](../../base/lm/harness/docs/transcript-projection.md#exact-quote-source-reads)
bounds compressed replay and input ledger reads.

A positional item ID alone returns 422. Previously saved quote excerpts
remain readable. An unavailable agent host or an exhausted source read budget
returns 503. A foreign source, an absent source block or a running reply
returns 422.
