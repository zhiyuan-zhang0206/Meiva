# Preserve inbox operation identity across pickup and transfer

An inbox receipt and a confirmed input can refer to the same operation even when
the owner and its route generation change. The operation identity is derived
from the target agent, the authenticated origin and the retry key. Keeping it
with the receipt in the accepting transaction lets the runtime index carry the
same identity from a verified input binding. Identical content can occur in
multiple distinct operations. Placement generation and numeric SQLite cursors
can answer ordering questions while the operation identity stays stable.

The pending-inbound projection consumes the committed inbox fact. An input
projection can suppress that pending fact only after the runtime supplies a
verified binding in the same agent scope.

A partial copy must not turn a previously committed operation into an empty
history result or an admissible retry. Both records retain the operation identity
so either can identify an incomplete pair. The verified fact checks the stored
principal and recomputes the original request digest from the committed kind,
content, and metadata. Future consumption state remains separate from the
request identity.
