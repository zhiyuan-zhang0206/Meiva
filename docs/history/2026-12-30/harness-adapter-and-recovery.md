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
