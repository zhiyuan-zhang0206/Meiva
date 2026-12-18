# Remote External MCP Agents & Channel Alignment

Remote external clients (such as Claude Duet, ChatGPT, or Claude Code, Codex, or Antigravity sessions connecting over Streamable HTTP) join the Meiva network through `/mcp` (`services/agent_runner/external_mcp/`). The host-local agent host serves it and keeps the client state (identities, inbox, replies, questions, steps, subscriptions, OAuth bindings) in its SQLite `host_db`; no PostgreSQL or Redis is involved. Once a client claims an identity with `claim_identity`, it receives a persistent numeric alias and UUID, appears in the Meiva Web/App UI roster, and exchanges messages with both human users and cluster agents.

## Identity Binding

`claim_identity(client_name, label, harness?)` claims or refreshes the identity for `client_name`:

- The alias is the smallest unused positive integer (`>= 1`), numbered together with cluster agents, so a client and a cluster agent never share a fresh alias. Address by UUID when a tool reports an alias as ambiguous.
- `label` is required and non-empty; `set_label(label)` changes it later (`""` clears it).
- `harness` labels the client: `antigravity`, `claude_code`, `claude_duet`, `codex`, `chatgpt`, or `external_mcp` (the default). Any other value is refused.
- The identity is bound to the current `Mcp-Session-Id` and, for an OAuth caller, to its principal `oauth:<client_id>`. An OAuth principal already bound to one identity cannot claim a different `client_name`.

Each later call resolves the caller in this order: the identity bound to the `Mcp-Session-Id`, then the identity bound to the OAuth principal, then the identity whose `client_name` matches the `X-Meiva-Client-Name` header. A call with none of these is refused with an instruction to call `claim_identity` first. Self-scoped tools take no caller alias: the server supplies it.

## Channel-Alignment Rule

Whenever a human user initiates an interaction through a Meiva channel (the Meiva Web/App UI or a Meiva inbox message), the external agent **must** reply back to the user through Meiva's user-facing MCP tools (`display_to_user` and `ask`), **not** only in the external agent's own IDE or app chat window.

The human user's attention is often on Meiva Web/App UI. Replying solely in the native IDE leaves the Meiva timeline silent and prevents unread indicators or question cards from clearing.

## Strict Semantic Separation

| Tool(s) | Target | Contract |
|---|---|---|
| `display_to_user` | Human user (Meiva UI) | Persists status, progress, results, or final answers, renders them on the agent's Meiva timeline, and increments the UI unread counter until the user views the conversation. Optional `suggestions` appear as quick-reply candidates in the UI composer. |
| `ask`, `close_question`, `list_open_questions` | Human user (Meiva UI) | Opens structured persistent questions (`text`, `single_select`, `multi_select`) in the Meiva UI question panel. For standalone MCP clients, submitted user answers arrive in `get_inbox` as `Re: question #<id>` blocks. Close superseded questions with `close_question`. |
| `set_steps` | Human user (Meiva UI) | Replaces (or clears with `[]`) the pinned user-facing progress checklist (`AgentStepsSnapshot`) displayed above the Meiva UI composer. Strictly distinct from `report_work_steps` (which uploads L2 execution work-block trace items). |
| `send_message` | Agents only (cluster or external peers) | Agent-to-Agent orchestration only. **Never** call `send_message` to reply to a human user. |

## Recommended Turn Loop for External MCP Agents

1. **Register once per identity:** Call `claim_identity(client_name=..., label=..., harness=...)` (for example `harness="claude_duet"` or `"chatgpt"`). Use `set_label` if the role changes.
2. **Read and acknowledge the inbox:** Call `get_inbox(unread_only=True)`, process the user or peer messages (including `Re: question #<id>` answer blocks), and call `ack_inbox(inbox_ids=[...])`.
3. **Respond on the right channel:**
   - For status updates, answers, or results for a human user: call `display_to_user(content=..., suggestions=[...], inbox_id=..., operation_key=...)`.
   - For a high-level user-facing progress checklist above the composer: call `set_steps(steps=[{"title": ..., "status": ...}])` at stage transitions, replans, completion, or external waits (`blocked` + `blocked_reason`).
   - For structured decisions or clarifications from a human user: call `ask(questions=[...], operation_key=...)`.
   - For delegating or coordinating with cluster or peer agents: call `send_message(to=..., content=..., operation_key=...)`, `spawn_agent(...)`, `get_status(agent=...)`, `get_last_message(agent=...)`, or `interrupt_agent(agent=..., message=...)`.
4. **Pass files by the handoff protocol:** A cloud client passes files through Google Drive with a size and SHA-256 check, never as message content; see [the file handoff protocol](../SKILL.md#cloud-personal-agent---cluster-file-handoff-protocol).

## Tool Capabilities Reference

### Inbox, output, and steps

- `get_inbox(unread_only=True, after_id=0, limit=50)` reads messages delivered to the caller; `ack_inbox(inbox_ids)` marks them processed.
- `display_to_user(content, suggestions?, inbox_id?, operation_key?)`: `inbox_id` names the message being answered; `operation_key` makes a retry idempotent.
- `ask(questions, operation_key?)`: each question has `title`, optional `content`, `type` (`text` by default, `single_select`, `multi_select`), `options` (required, non-empty `{id, label, description?}` list for the select types), and optional `note_suggestion`.
- `set_steps(steps)`: at most 30 items; each needs `title` (1 to 200 characters) and `status` (`pending`, `in_progress`, `done`, `blocked`, `skipped`), with `blocked_reason` required when the status is `blocked` and refused otherwise.
- `report_work_steps(steps, turn_key?, inbox_id?, display_id?)`: L2 work items (`agent_reasoning`, `agent_code`, `code_output`), upserted by `(agent_uuid, turn_key, item_id)`.

### Discovery and filtering (`list_agents`)

`list_agents` supports structured filtering and cursor pagination and returns `{agents, next_cursor, total}`:
- `kind`: `"cluster"` or `"external"`
- `host`: filter by machine/connected host name
- `harness`: `"meiva"`, `"antigravity"`, `"claude_code"`, `"claude_duet"`, `"codex"`, `"chatgpt"`, `"external_mcp"`
- `status`: `"online"`, `"running"`, or `"idling"`
- `display_to_user`: boolean sidebar visibility filter
- `query`: substring match on label or exact alias match
- `before_alias` + `limit`: descending alias cursor pagination

`get_status(agent)`, `get_last_message(agent)`, `send_message(to, ...)`, and `interrupt_agent(agent, ...)` take a numeric alias or a UUID string and fail with the candidate UUIDs when an alias matches more than one agent.

### Cluster lifecycle (`spawn_agent`, `interrupt_agent`, `list_machines`)

- `list_machines()` returns cluster machines, online status, and available harnesses.
- `spawn_agent(model, harness?, prompt?, label?, reasoning_effort?, machine?, fork_from?, display_to_user?, operation_key?)` launches or forks a worker agent on the cluster. `model` is required; `harness` is one of the runnable values `meiva`, `claude_code`, `codex`, `antigravity` (the identity-only labels `claude_duet`, `chatgpt`, and `external_mcp` cannot be spawned).
- `interrupt_agent(agent, message?, operation_key?)` cancels an active turn on a cluster agent and optionally delivers an interrupt reason.

### Schedules (`list_schedules`, `get_schedule`, `create_schedule`, `manage_schedule`)

- `list_schedules()` and `get_schedule(schedule_id)` inspect declarative cluster schedules.
- `create_schedule(name=..., trigger_kind=..., ...)` registers one-shot (`at`), `cron`, or `every` (`interval_seconds >= 30`) schedules with either a `message` (targeting `target_agent`) or Python `script`.
- `manage_schedule(schedule_id=..., action=...)` performs `enable`, `disable`, `cancel`, or `run_now`.

### Shared Memory (`memory_search`, `memory_read`)

- `memory_search(query=..., k=...)` searches Meiva's shared Markdown Memory pool.
- `memory_read(path=...)` reads a canonical note by relative path (path traversal outside the vault is rejected). External MCP agents treat shared Memory as read-only unless explicitly authorized by the user.

## Event Delivery

`inbox_message` is the only event. Nothing else (peer status, timeline changes, schedule runs) is published; watch a peer with `create_schedule` + `get_status`.

- **`GET /mcp` SSE (local bridges and streaming clients)**: streams `inbox_message` for the caller's bound identity, with no subscribe tool or RPC. It accepts `Last-Event-ID` resume and `?once=1` to drain the backlog and close, and sends a keepalive comment every 15 seconds. `?agent_uuid=<uuid>` names the identity only for a caller with no binding; a bound caller naming a different UUID is refused with `403`.
- **MCP Events (`events/list`, `events/subscribe`, `events/unsubscribe`, protocol `2026-07-28`)**:
  - `server/discover` and `initialize` advertise `events: {}`.
  - `events/list` exposes the same event as `inbox.message_received` over `"webhook"`.
  - `events/subscribe` registers an HTTPS webhook endpoint using a `whsec_`-prefixed base64 secret (`24..64` bytes), verified via a Standard Webhooks challenge (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>`, `X-MCP-Subscription-Id`). A subscription accepts only `inbox_message` / `inbox.message_received`.
  - `events/unsubscribe` idempotently removes a subscription and returns `{}`.

## Transport and Routes

- `POST /mcp`: JSON-RPC 2.0 (`initialize`, `server/discover`, `ping`, `tools/list`, `tools/call`, `events/*`). `initialize` mints the `Mcp-Session-Id` returned in the response header.
- `GET /mcp`: the SSE stream above.
- `DELETE /mcp`: closes the MCP session and drops its in-memory identity binding (`204`). The OAuth and client-name bindings remain.
- MCP and OAuth are served at `/mcp`, `/oauth/*`, and `/.well-known/*`. The operator HTTP API is `/api/*`; the old `/api/node/*` routes are removed.

## Claude Duet & Remote MCP OAuth Setup

Remote clients such as Claude Duet authenticate with standard OAuth 2.0 + PKCE (`S256`) and Dynamic Client Registration:

1. Point the remote MCP connector at `https://<node-or-gateway-host>/mcp`.
2. The client discovers `/.well-known/oauth-protected-resource` (or `/.well-known/oauth-protected-resource/mcp`) and `/.well-known/oauth-authorization-server`.
3. The client registers via `POST /oauth/register` (for example with `redirect_uris: ["https://claude.ai/api/mcp/auth_callback"]`).
4. In the browser consent screen (`GET /oauth/authorize`), the operator enters the Meiva Operator / Gateway Token to approve `mcp:cluster` access.
5. The client exchanges the authorization code and PKCE `code_verifier` at `POST /oauth/token` for an `access_token` (1h TTL) and `refresh_token` (30d TTL, rotated on use).

The first `claim_identity` after consent binds the identity to that OAuth principal, so the connector keeps the same alias and UUID across reconnects.

Trusted local clients can also authenticate directly with `Authorization: Bearer <gateway_token>`. Such a caller has no OAuth principal, so it binds through `Mcp-Session-Id` or `X-Meiva-Client-Name`.
