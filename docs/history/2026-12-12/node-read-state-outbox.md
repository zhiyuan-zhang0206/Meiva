# Durable read-state acceptance belongs to the ingress node

The ingress node can commit acceptance while the target owner is unreachable. That
commit authorizes a queued response. The target's own durable acknowledgement will
establish delivery once the dispatcher and acknowledgement boundary are connected.

The queue checks the signed ingress grant against committed membership before
any lookup, under the same node gate and transaction. Routing information can
change during a transfer, so the key binds the principal to the agent UUID and
canonical command. A retry can seek the current owner without changing the command
or generating another queue record.

Each durable command stays in its issuing cluster and ingress scope. If an
existing database is reopened under a different enrollment, that identity cannot
read or re-sign commands accepted by the old ingress.

The node database now binds one queue scope on first use and rejects a different
enrollment before reading or writing queue records. This rejects accidental reuse
of the database by a second ingress.

Only an empty queue can establish its enrollment. A partial database copy can
contain commands without the binding, so assigning that queue to the next
authorized ingress would permit it to resume commands accepted elsewhere.

The drain records the route and digest of the exact signed request before
making a remote call. A newer route replaces the previous attempt, so a late
acknowledgement cannot settle a command for a different attempt. The queued
command and its idempotency receipt survive settlement.

The target signs the canonical result after the agent transaction exits
successfully. Ingress verifies that signed result against current enrolled
membership and the recorded request before changing its own queue. Loss of a
response permits a retry of the same operation, which can return the original
committed result for a newly signed route.
