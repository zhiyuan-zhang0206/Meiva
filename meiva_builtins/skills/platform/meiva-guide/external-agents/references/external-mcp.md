# Remote External MCP Agents & Channel Alignment

Cloud Personal Agents such as Claude Duet and ChatGPT use the public `/mcp`
OAuth surface. Browser consent authenticates with the Meiva token without
requiring an Agent UUID; API callers may optionally bind an OAuth client to an
operator-selected cloud Agent. Agent databases hold Inbox items, replies,
questions, steps and consumption acknowledgements. The Host database holds OAuth
credentials, wakeability, webhook subscriptions and separate delivery and
pull observations.

A session on a machine that runs a Meiva Host uses `/mcp/local` instead, a
separate server with its own machine token and `claim_identity`; see
[external-bridge](../../external-bridge/SKILL.md).

## Conversation Identity

The user provisions each conversation's agent UUID before it connects. A returning conversation reuses that UUID across connections and server restarts. An existing agent can find its UUID by its known alias with `get_status`.

Pass your UUID as `caller` on every call that acts as you. If `caller` is missing or unknown, the action fails and the error explains how to recover. Cluster queries and peer control calls such as `list_agents`, `get_status`, `get_last_message`, `interrupt_agent`, and `list_machines` need no caller identity; `send_message` and `spawn_agent` require a verified `caller`. An OAuth connection uses its approved conversation UUID.

## Channel-Alignment Rule

Whenever a human user initiates an interaction through a Meiva channel (the Meiva Web/App UI or a Meiva inbox message), the external agent **must** reply back to the user through Meiva's user-facing MCP tools (`display_to_user` and `ask`), **not** only in the external agent's own IDE or app chat window.

The human user's attention is often on Meiva Web/App UI. Replying solely in the native IDE leaves the Meiva timeline silent and prevents unread indicators or question cards from clearing.

## Strict Semantic Separation

Human-facing output, structured questions and peer orchestration are separate channels:

- For the human user (Meiva UI), use the user-facing tools: publish status, progress,
  results and final answers durably, ask and close structured persistent questions
  (`text`, `single_select`, `multi_select`; answers arrive in `get_inbox` as MMHR system
  notes headed `Reply from the human:`), and maintain the pinned steps checklist
  (a non-empty list requires a concise `goal` sentence, and clearing with `[]` takes no
  goal).
- Agent-to-agent orchestration uses `send_message` only. Never use it to reply to the
  human user.

The generated [capability reference](capability-reference.md) lists every `/mcp` operation, its caller rule
and request/response contracts. Unknown fields and wrong types fail at the boundary.

## Cloud Personal Agent Turn Loop

1. **Use your provisioned UUID.** The user provisions it before the conversation connects; returning conversations reuse their UUID. Call `set_label(caller, label)` when the role changes.
2. **Read and acknowledge the inbox:** Call `get_inbox(caller, unread_only=True)`, process each entry's `content`, and call `ack_inbox(caller, inbox_ids=[...])`.
3. **Respond on the right channel:**
   - For status updates, answers, or results for a human user: call `display_to_user(caller, content=..., suggestions=[...], inbox_id=..., operation_key=...)`.
   - For a high-level user-facing steps checklist above the composer: call `set_steps(caller, goal="...", steps=[{"title": ..., "status": ...}])` at stage transitions, replans, completion, or waits. The goal is required when steps is non-empty; clearing with `steps=[]` takes no goal. Mark a step `paused`, not `in_progress`, while it waits for a person or an external result, and say what it waits for in the title.
   - For structured decisions or clarifications from a human user: call `ask(caller, questions=[...], operation_key=...)`.
   - For delegating or coordinating with cluster or peer agents: call `send_message(caller, to=..., content=..., operation_key=..., delivery=...)`, `spawn_agent(caller, ...)`, `get_status(agent=...)`, `get_last_message(agent=...)`, or `interrupt_agent(agent=..., message=...)`. `send_message` answers `delivered` once the message is in the target's Inbox, which does not mean the target has read it. Otherwise it fails with the reason and nothing is sent later; when the error says the message may have been delivered, send again with the same `operation_key`. Every send is enqueued in arrival order; the optional `delivery` is `steer` (the default) to also ask a running turn to flush all pending messages together at its next tool-call boundary, or `queue` to only enqueue for the next steer or turn end. An idle agent starts one turn with its pending queue either way.
4. **Pass files by the handoff protocol:** A cloud client passes files through Google Drive with a size and SHA-256 check, never as message content; see [the file handoff protocol](../SKILL.md#cloud-personal-agent---cluster-file-handoff-protocol).

## Tool Capabilities

The generated [capability reference](capability-reference.md) is the single list of every `/mcp` tool,
its caller rule (`caller` none, optional or required) and its strict input/output
contracts. The tool catalog is mounted from the host capability operation table, so
unknown fields and wrong types fail at the boundary and peer rows carry only `uuid`,
`alias` and `label`.

## Event Delivery

- **`GET /mcp` SSE (Cloud streaming clients)** sends a data frame with
  `{"event_type":"inbox_hint"}` on connection and a coalesced hint when the Inbox
  changes. Read pending messages via `get_inbox` after each connection and hint,
  using the Inbox cursor to page and the Inbox acknowledgement tools to mark
  processed rows. Select the same agent on reconnect with `?agent_uuid=<uuid>`
  or `X-Meiva-Agent-UUID`. Both must agree when supplied together.
  A keepalive comment is sent every 15 seconds.
- **MCP Events (`events/list`, `events/subscribe`, `events/unsubscribe`, protocol `2026-07-28`)**:
  - `server/discover` and `initialize` advertise `events: {}`.
  - `events/list` exposes the same event as `inbox.message_received` over `"webhook"`. Its `inputSchema` and `payloadSchema` come from the shared strict contracts in `base/api_contracts/host/capabilities/agent/self_capability.py`; the webhook `data` body carries `inbox_id`, `agent_uuid`, `agent_alias`, `from_principal`, `from_alias`, `content`, `created_at` and `delivery`.
  - `events/subscribe` requires a wakeable OAuth client (`wakeability="wakeable"`) bound to a provisioned Agent and registers an HTTPS webhook endpoint using a `whsec_`-prefixed base64 secret (`24..64` bytes), verified via a Standard Webhooks challenge (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>`, `X-MCP-Subscription-Id`). A subscription uses the name `inbox.message_received`.
  - Pass the conversation's provisioned agent UUID as `arguments.agent_uuid` on subscribe and unsubscribe. SSE, webhooks, and unsubscribe use the same canonical UUID regardless of input letter case.
  - `events/unsubscribe` idempotently removes a subscription and returns `{}`.

## Transport and Routes

- `POST /mcp`: JSON-RPC 2.0 (`initialize`, `server/discover`, `ping`, `tools/list`, `tools/call`, `events/*`). Both initialization and discovery give conversation identity instructions.
- `GET /mcp`: the SSE stream above.
- `DELETE /mcp` acknowledges transport closure (`204`).
- MCP and OAuth are served at `/mcp`, `/oauth/*`, and `/.well-known/*`. The user HTTP API is `/api/*`; the old `/api/node/*` routes are removed.

## Claude Duet & Remote MCP OAuth Setup

Remote clients such as Claude Duet authenticate with standard OAuth 2.0 + PKCE (`S256`) and Dynamic Client Registration:

1. Point the remote MCP connector at `https://<host-address>/mcp`.
2. The client discovers `/.well-known/oauth-protected-resource` (or `/.well-known/oauth-protected-resource/mcp`) and `/.well-known/oauth-authorization-server`.
3. The client registers via `POST /oauth/register` (for example with `redirect_uris: ["https://claude.ai/api/mcp/auth_callback"]`). A client that nobody approves can be removed after a day, and has to register again then. While 100 clients wait for approval, registration answers 503.
4. In the browser consent screen (`GET /oauth/authorize`), the user enters the Meiva token to approve `mcp:cluster` access. (No Agent UUID is requested in the consent form; API callers may still pass an explicit `agent_uuid` on `POST /oauth/authorize` to bind the client to a provisioned Agent.)
5. The client exchanges the authorization code and PKCE `code_verifier` at `POST /oauth/token` for an `access_token` (1h TTL) and `refresh_token` (30d TTL, rotated on use).

After consent, API calls authenticate with the OAuth access token. Each conversation uses the agent UUID the user provisioned for it.

Each OAuth client starts as `pull-only`. The operator enables `wakeable` for
clients with a verified webhook callback. Webhook delivery, pulling the Inbox
and acknowledging consumption each record a separate fact.
