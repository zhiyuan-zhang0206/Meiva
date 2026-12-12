# Node timeline status

The runner-local cutover moves receipt authority and timeline reads to the
node API. The status components can be reviewed with fixtures before the
cutover wiring exists. Their inputs describe view data, so the eventual
adapter can consume the node's actual wire contract.

Keep execution evidence, index freshness and body availability independent.
A provider can keep writing while its index catches up, and a peer can retain
the last indexed watermark after losing contact with the owner. An old entry
timestamp alone establishes neither a replication lag nor an execution failure.

Keep inbox settlement distinct from execution completion. A durable outbox
acceptance is a useful receipt during a partition, while inbox delivery requires
the receiving owner to commit. Processing and completion describe the inbox
message, even when the agent has other work in progress.

[Runner-local authority design](https://github.com/zhiyuan-zhang0206/Meiva/pull/9684)

Update: User review simplified the visible states and removed the timing
readouts. See [the revised presentation](simplify-node-timeline-status.md).
