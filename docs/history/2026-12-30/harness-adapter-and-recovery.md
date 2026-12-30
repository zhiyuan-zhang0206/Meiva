# One adapter boundary for managed harness delivery

The delivery lane needs the same operations for the native process and the external
CLIs. Selecting an adapter at composition keeps provider-specific startup, event
interpretation, record lookup and shutdown with the code that knows the protocol.
A historical turn selects its adapter by the harness that wrote it, including after
an Agent changes harnesses. The native fast committed receipt and independent call
cursor retain their existing wire formats.

A Host crash can leave the harness writer alive. Recovery uses the same recorded
process identity as session opening and waits for a successful reap before reading
cold evidence. A surviving writer leaves the lane unsettled and another attempt can
recover the final record once the writer is gone.

A previously offered input can run again only when a complete record for its writer
can establish absence. Unavailable and incomplete records leave the input waiting.
In particular, a fresh external session's complete transcript says nothing about an
offer that predates that session's binding. A harness switch likewise keeps offers made
before the durable handoff out of the new harness's negative evidence. This avoids
repeating side effects when a provider wrote the command but lost or delayed the transcript.

The Host continues to use native EOF shutdown and explicit interrupt for external
front turns. Each adapter requests its own shutdown behavior through the shared lane.

## Antigravity preview and record ownership

The Host now reads provider records for all durable replies and publication.
Antigravity can keep its ACP process and accept the next prompt even when
earlier requests have pending output. In an isolated agy 1.6.5 probe, prompts
sent during a timer wake or child callback were accepted immediately. Agy
sometimes merged the background and foreground text in one planner and
sometimes omitted the background reply.

Attempting to reconstruct that boundary from the ordering and counters of ACP
frames required matching echoed text, reconciling tool output and sometimes
closing a healthy process. The preview now follows the foreground stream,
where a late frame can be transiently visible. The provider record governs
persistent output and model-call usage. A record change can wake the projector
on its own, so an idle callback needs no synthetic foreground lifecycle.

Agy 1.6.5 also omitted zero-width format characters from a real user input on
disk. Normalizing the sent and recorded text symmetrically restores the
input binding while preserving existing ordinary-text digests and the proof
of a particular provider row.

[Antigravity adapter rationale](../../../base/lm/harness/antigravity/docs/antigravity.md)

## Replace retained timeline history after a stream resync

A large historical insert can shift more rows than the Host can replay. The
newest page can still overlap the old cache by sequence number while rows
outside the page have moved or changed status. Treating that overlap as proof
of continuity left old user inputs in the current conversation and allowed
work summaries to use those inputs as their start.

A resync makes the next successful tail read authoritative for the loaded
history. The last readable rows remain visible while it loads. Older reads
belong to the set of pages they were requested from, since a fresh snapshot
can reuse the same numeric paging cursor after a reorder.
