# Owner pending message parity

Original Chat uses the composer dock to distinguish messages waiting for the
agent from input the agent has claimed. Keep that boundary on the Owner path by
projecting the dock and the conversation from the same timeline read. A separate
queue endpoint would let the two views disagree during a claim and require a
second authorization and refresh path. When queued inputs fill the latest page,
read through to the first claimed turn so the dock and the active turn remain
visible without requiring the user to load older messages.

The operator watch wakes after a durable mutation. An enqueue can commit while
the executor is busy or fenced, so executor progress alone cannot keep another
browser tab current. A fresh HTTP receipt bridges the sender to the next watch
read. If the watch arrives first, the browser send ID identifies the same input.

See [the send feedback decision](owner-pending-send-feedback.md) for the
follow-up on when the sender sees the pending row.
