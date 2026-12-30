# Harness delivery: inputs, acknowledgements, turns

The Host offers a keyed input batch to a harness session and reads its evidence
on the session's `events()` stream. The reason for separate receipt and context
acknowledgements is recorded in
[External harness delivery](../../../../docs/decisions/agents/graph/2026-11-11-harness-delivery-two-acks.md).

## Offering input

The Host builds one `HarnessInput` for a batch of inbox rows. Its key is derived
from the agent UUID and the batch's inbox row IDs so it is stable across
redelivery. External adapters receive ordered text and media blocks. The native
Meiva Harness receives the inbox members in a structured prompt and renders
them itself.

The Host records the offer before calling `deliver()` for a new turn. When a
turn is active, it calls `steer()` with the input, the target turn ID and its
generation. A stale target returns false and the Host withdraws the offer.
Returning from a write establishes only what the adapter can prove about the
handover. The Host uses the event stream and the session record to determine
what reached the model.

An adapter process generation begins at 1 and increases when the same session
starts a replacement process. Events that carry a generation identify the
process that produced them. The Host also fences its reader by session identity,
and a targeted steer uses the generation from `TurnStarted`.

## Delivery evidence

| Event | Meaning |
|---|---|
| `InputReceived` | ACK 1. A strong receipt records provider acceptance. A weak receipt records the write or request succeeding. |
| `InputInContext` | ACK 2. The input reached the context of the named turn. |
| `InputRejected` | The adapter has evidence the input was refused. The Host releases the offer. |
| `InputLost` | The adapter lost track of an input before confirming context. The Host checks the provider record. |
| `TurnStarted` | Opens a turn for offered input or a turn started independently by the harness. |
| `TurnCompleted` | Reports completion of the named turn, including whether it was interrupted. |
| `TurnFaulted` | Reports a turn-scoped failure. |

On `InputInContext`, the Host attributes the offer to the active turn and marks
the matching timeline rows complete, promoting them to the tail. Terminal turn
events drive turn settlement. Input settlement can also use the provider record,
including after a Host crash. The Host retries only offers that it knows were
refused or whose input is proven absent from the record. The receipt ledger in
`delivery/ledger.py` keeps repeated adapter facts from emitting duplicate events.

A provider-started turn keeps its own identity throughout the stream. Its
text, tools and completion are attributed to that turn. See
[transcript projection](transcript-projection.md) for how the Host reads
durable output independently of the live preview.

## External adapter evidence

| Adapter | ACK 1 | ACK 2 |
|---|---|---|
| Codex | Successful `turn/steer` or `turn/start` response | `item/completed` for a matching user message |
| Claude Code | Successful stdio write | Echo of the input UUID or a matching opening record |
| Antigravity | Successful ACP prompt write | Matching user echo, a verified transcript receipt, or a non-cancelled prompt result that still owns the request boundary |

Claude Code de-duplicates by user message UUID, including across resume. This
lets the adapter and the provider record identify the same input independently.
