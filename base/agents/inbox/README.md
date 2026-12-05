# Agent inbox

## What it is

`base/agents/inbox/` owns the writes and reads over the agent inbox that used to sit in
`base/db/__init__.py`. `base/db` keeps the connection policy, the `Database` handle and the
agent-table primitives (`create_agent`, `agent_exists`, `list_agents`, `fetch_one`); everything
that needs agent contracts, the audit log, the event bus or the cluster wake keys lives here, so
the database layer imports none of them.

## Core responsibilities

- `insert.py` — `insert_inbound_message` (self-committing: row, audit fact, post-commit emit and
  wake), `insert_inbound_message_in_transaction` (the caller owns commit and wake),
  `insert_spawn_prompt_in_transaction` / `announce_spawn_prompt` and `emit_prepared_event`. The
  lineage audit fact (`send_message`, `terminate`, `restart`, `cancel`, `resurrect`, `fork`, …) is
  recorded in the same transaction as the row. If Postgres rejects the audit
  insert, the failed transaction must be rolled back without any committed inbound
  row or audit fact; post-commit emit and wake cannot run.
- `wake.py` — `publish_inbound_wake`: best-effort Redis publish plus the durable wake-key
  breadcrumb. It returns whether the wake reached Redis; callers that meter delivery must read it.
- `compact.py` — `insert_compact_request_inbound`, the native compact envelope.
- `rows.py` — `InboundRow` and `list_pending_inbounds`.
  A Timeline V2 chat leaves the pending strip once the host selects its
  reservation for dispatch and indexes the original inbox reference.
  The web reader can briefly retain previously known pending IDs whose pickup
  is still in the latest active timeline window, so two concurrent reads can
  exchange the body without a blank row. Legacy readers use their existing
  provider and record visibility rules.

## Key dependencies

- [Inbound Provenance Facts](../messages/docs/inbound-provenance.md) — provenance facts stored with an
  inbound row.
## Entry points

- `base/agents/inbox/insert.py:insert_inbound_message`
- `base/agents/inbox/wake.py:publish_inbound_wake`


Peer chats, spawn prompts and fork markers retain an optional W3C trace context
alongside the inbound. The sender's audit event and stored context share the
active producing span. A turn links to that span when it claims the native
inbound or reserves it for an external harness. The carrier is stored apart
from the message payload, so retry matching still compares only the original
message identity.
