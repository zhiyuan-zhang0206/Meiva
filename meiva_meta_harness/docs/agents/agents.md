# Agent contracts and evidence

`base/agents/` owns cross-process agent identity, messages, observation and history.
Its component nodes describe the current contracts and implementation.
`recovery/` groups shared page-recovery notices and durable automatic-recovery gates.

## Documented components

- [Agent harness identity](harness/harness.md) — Harness identity, birth and restart switching, and its local availability probe
  ([launchable set and the birth gate](harness/launchable-and-birth.md),
  [which models a harness runs](harness/harness-models.md)).
- [Agent inbox](../../domain/inbox/README.md) — Agent inbox.
- [External Caller Profiles](../../../base/agents/messages/docs/external_caller.md) — External Caller Profiles.
- [Message Metadata Contract](../../../base/agents/messages/docs/kwargs.md) — Message Metadata Contract.
- [SDK-call counting](../../../meiva/support/sdk/docs/call-counting.md) — The per-execution tally of public SDK calls.

- [Attachment storage](../../domain/upload_delivery/docs/storage.md) — How browser attachments are stored and copied to a workspace.
