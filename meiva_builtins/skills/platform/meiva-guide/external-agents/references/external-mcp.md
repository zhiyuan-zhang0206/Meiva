# Remote External MCP Agents & Channel Alignment

Remote external clients (such as Claude Duet, ChatGPT, or Claude Code, Codex, or Antigravity sessions connecting over Streamable HTTP) join the Meiva network through `/mcp` (`services/agent_runner/external_mcp/`). The host-local agent host serves it and keeps the client state (identities, inbox, replies, questions, steps, subscriptions, OAuth registrations and tokens) in its SQLite `host_db`; no PostgreSQL or Redis is involved. Once a client claims an identity with `register_agent`, it receives a persistent numeric alias and UUID, appears in the Meiva Web/App UI roster, and exchanges messages with both human users and cluster agents.

## Conversation Identity

A new conversation calls `register_agent(label)` once. Use the conversation title for `label` and remember the returned `uuid`. The result also contains the agent's numeric `alias` and `label`. A returning conversation reuses its UUID across connections and server restarts. An existing agent can find its UUID by its known alias with `get_status`.

Pass your UUID as `caller` on every call that acts as you. If `caller` is missing or unknown, the action fails and the error explains how to recover. Cluster queries and peer control calls such as `list_agents`, `get_status`, `get_last_message`, `interrupt_agent`, and `list_machines` need no caller identity; `send_message` and `spawn_agent` require a verified `caller`. Conversations can use independent UUIDs through a shared OAuth connection.

## Channel-Alignment Rule

Whenever a human user initiates an interaction through a Meiva channel (the Meiva Web/App UI or a Meiva inbox message), the external agent **must** reply back to the user through Meiva's user-facing MCP tools (`display_to_user` and `ask`), **not** only in the external agent's own IDE or app chat window.

The human user's attention is often on Meiva Web/App UI. Replying solely in the native IDE leaves the Meiva timeline silent and prevents unread indicators or question cards from clearing.

## Strict Semantic Separation

| Tool(s) | Target | Contract |
|---|---|---|
| `display_to_user` | Human user (Meiva UI) | Persists status, progress, results, or final answers, renders them on the agent's Meiva timeline, and increments the UI unread counter until the user views the conversation. Optional `suggestions` appear as quick-reply candidates in the UI composer. |
| `ask`, `close_question`, `list_open_questions` | Human user (Meiva UI) | Opens structured persistent questions (`text`, `single_select`, `multi_select`) in the Meiva UI question panel. For standalone MCP clients, submitted user answers arrive in `get_inbox` as MMH system notes headed `Reply from the human:`. Close superseded questions with `close_question`. |
| `set_steps` | Human user (Meiva UI) | Replaces (or clears with `[]`) the pinned user-facing steps checklist (`AgentStepsSnapshot`) displayed above the Meiva UI composer. A non-empty list requires a concise `goal` sentence stating what the steps accomplish; the UI shows the goal as the panel header. Strictly distinct from `report_work_steps` (which uploads L2 execution work-block trace items). |
| `send_message` | Agents only (cluster or external peers) | Agent-to-Agent orchestration only. **Never** call `send_message` to reply to a human user. |

## Recommended Turn Loop for External MCP Agents

1. **Use your UUID.** A new conversation calls `register_agent(label=...)` once. Returning conversations reuse their UUID. Call `set_label(caller, label)` when the role changes.
2. **Read and acknowledge the inbox:** Call `get_inbox(caller, unread_only=True)`, process each entry's `content`, and call `ack_inbox(caller, inbox_ids=[...])`.
3. **Respond on the right channel:**
   - For status updates, answers, or results for a human user: call `display_to_user(caller, content=..., suggestions=[...], inbox_id=..., operation_key=...)`.
   - For a high-level user-facing steps checklist above the composer: call `set_steps(caller, goal="...", steps=[{"title": ..., "status": ...}])` at stage transitions, replans, completion, or external waits. The goal is required when steps is non-empty; clearing with `steps=[]` takes no goal. Describe waits in the title.
   - For structured decisions or clarifications from a human user: call `ask(caller, questions=[...], operation_key=...)`.
   - For delegating or coordinating with cluster or peer agents: call `send_message(caller, to=..., content=..., operation_key=..., delivery=...)`, `spawn_agent(caller, ...)`, `get_status(agent=...)`, `get_last_message(agent=...)`, or `interrupt_agent(agent=..., message=...)`. Every send is enqueued in arrival order; the optional `delivery` is `steer` (the default) to also ask a running turn to flush all pending messages together at its next tool-call boundary, or `queue` to only enqueue for the next steer or turn end.
4. **Pass files by the handoff protocol:** A cloud client passes files through Google Drive with a size and SHA-256 check, never as message content; see [the file handoff protocol](../SKILL.md#cloud-personal-agent---cluster-file-handoff-protocol).

## Tool Capabilities Reference

### Inbox, output, and steps

- `get_inbox(caller, unread_only=True, after_id=0, limit=50)` returns `{agent_uuid, messages}`. Each message's `content` is plain human chat or a `<system_note>` containing a question reply, peer message, schedule fire, watcher or shell notice, or lifecycle update. The first line inside the tags identifies the input and sender. A peer's UUID, alias, and label appear when available. Each message also carries `delivery` (`steer` or `queue`): when a client sees a `steer` row it processes all pending rows in arrival order at its next tool boundary (earlier `queue` rows included), while `queue` rows wait for its turn's end. A paired Antigravity host holds `queue` rows while its Cascade is running or unavailable, releases every held row together with an arriving `steer` row in arrival order, and releases all held rows on idle.
- `ack_inbox(caller, inbox_ids)` marks entries processed by their message IDs.
- `display_to_user(caller, content, suggestions?, inbox_id?, operation_key?)`: `inbox_id` names the message being answered; `operation_key` makes a retry idempotent.
- `ask(caller, questions, operation_key?)`: each question has `title`, optional `content`, `type` (`text` by default, `single_select`, `multi_select`), `options` (required, non-empty `{id, label, description?}` list for the select types), and optional `note_suggestion`.
- `set_steps(caller, goal, steps)`: at most 30 items; a non-empty list requires `goal` (1 to 200 characters, a concise natural-language sentence saying what the steps accomplish), and clearing with `steps=[]` takes no goal; each item needs `title` (1 to 200 characters) and `status` (`pending`, `in_progress`, `done`, `skipped`).
- `report_work_steps(caller, steps, turn_key?, inbox_id?, display_id?)`: L2 work items (`agent_reasoning`, `agent_code`, `code_output`), upserted by `(agent_uuid, turn_key, item_id)`.

### Discovery and filtering (`list_agents`)

`list_agents` returns `{agents, next_cursor, total}`. Each row has `uuid`, `alias`, and `label`. Filter by visibility or search by label substring, UUID, or alias. Use `before_alias` and `limit` for pagination.

`get_status(agent)` adds `status` (`running`, `idling`, or `unavailable` when it cannot be observed) to the peer row. `get_last_message(agent)` adds `text`. An agent target accepts a numeric alias as a JSON integer or decimal string, or the full UUID. An ambiguous alias returns the matching UUIDs. These peer-read tools and the peer-action tools are mounted from the host capability operation table with strict generated schemas: unknown fields and wrong types are rejected, and peer rows carry only `uuid`, `alias`, and `label`.

Status is read on demand. An attached Antigravity home publishes summary metadata
only in its synced `agent_summary` event, with no status field.

### Cluster lifecycle (`spawn_agent`, `interrupt_agent`, `list_machines`)

- `list_machines()` returns cluster machines, online status, and available harnesses. It is a strict capability row (bearer authentication, no `caller`); each result row has `name`, `status`, `local`, and `harnesses`.
- `spawn_agent(caller, model, harness?, prompt?, label?, reasoning_effort?, machine?, fork_from?, display_to_user?, operation_key?)` launches or forks a worker agent on the cluster; `caller` is required and verified, and the strict schema rejects unknown fields and wrong types. `model` is required; `harness` is one of the runnable values `meiva`, `claude_code`, `codex`, `antigravity` (the identity-only labels `claude_duet`, `chatgpt`, and `external_mcp` cannot be spawned). An absent `fork_from` is omitted from the result.
- `interrupt_agent(agent, message?, operation_key?)` requests interruption; it is callerless (bearer authentication is sufficient) and uses a strict schema. If the turn cannot be stopped, an explicit message is queued in the agent's inbox; without a message, a running turn is cancelled.

### Schedules (`list_schedules`, `get_schedule`, `create_schedule`, `manage_schedule`)

- `list_schedules()` and `get_schedule(schedule_id)` inspect this host's node schedules.
- `create_schedule(name=..., trigger_kind=..., ...)` registers one-shot (`at`), `cron`, or `every` (`interval_seconds >= 30`) schedules with a `message` and an explicit `target_agent`. Optionally pass `caller` to record the external creator.
- `manage_schedule(schedule_id=..., action=...)` performs `enable`, `disable`, `cancel`, or `run_now`.

### Shared Memory (`memory_search`, `memory_read`)

- `memory_search(query=..., k=...)` searches Meiva's shared Markdown Memory pool (`k` 1 through 50, default 5).
- `memory_read(path=...)` reads a canonical note by relative path (path traversal outside the vault is rejected). External MCP agents treat shared Memory as read-only unless explicitly authorized by the user.

## Event Delivery

`inbox_message` is the only event. Nothing else (peer status, timeline changes, schedule runs) is published; watch a peer with `create_schedule` + `get_status`.

- **`GET /mcp` SSE (local bridges and streaming clients)** streams `inbox_message` for the identity selected by `?agent_uuid=<uuid>` or `X-Meiva-Agent-UUID`. If both are supplied, they must identify the same agent. It accepts `Last-Event-ID` resume and `?once=1` to drain the backlog and close, and sends a keepalive comment every 15 seconds.
- **MCP Events (`events/list`, `events/subscribe`, `events/unsubscribe`, protocol `2026-07-28`)**:
  - `server/discover` and `initialize` advertise `events: {}`.
  - `events/list` exposes the same event as `inbox.message_received` over `"webhook"`.
  - `events/subscribe` registers an HTTPS webhook endpoint using a `whsec_`-prefixed base64 secret (`24..64` bytes), verified via a Standard Webhooks challenge (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>`, `X-MCP-Subscription-Id`). A subscription accepts only `inbox_message` / `inbox.message_received`.
  - Pass the UUID returned by `register_agent` as `arguments.agent_uuid` on subscribe and unsubscribe.
  - `events/unsubscribe` idempotently removes a subscription and returns `{}`.

## Transport and Routes

- `POST /mcp`: JSON-RPC 2.0 (`initialize`, `server/discover`, `ping`, `tools/list`, `tools/call`, `events/*`). Both initialization and discovery give conversation identity instructions.
- `GET /mcp`: the SSE stream above.
- `DELETE /mcp` acknowledges transport closure (`204`).
- MCP and OAuth are served at `/mcp`, `/oauth/*`, and `/.well-known/*`. The operator HTTP API is `/api/*`; the old `/api/node/*` routes are removed.

## Claude Duet & Remote MCP OAuth Setup

Remote clients such as Claude Duet authenticate with standard OAuth 2.0 + PKCE (`S256`) and Dynamic Client Registration:

1. Point the remote MCP connector at `https://<node-or-gateway-host>/mcp`.
2. The client discovers `/.well-known/oauth-protected-resource` (or `/.well-known/oauth-protected-resource/mcp`) and `/.well-known/oauth-authorization-server`.
3. The client registers via `POST /oauth/register` (for example with `redirect_uris: ["https://claude.ai/api/mcp/auth_callback"]`).
4. In the browser consent screen (`GET /oauth/authorize`), the operator enters the Meiva Operator / Gateway Token to approve `mcp:cluster` access.
5. The client exchanges the authorization code and PKCE `code_verifier` at `POST /oauth/token` for an `access_token` (1h TTL) and `refresh_token` (30d TTL, rotated on use).

After consent, API calls authenticate with the OAuth access token. New conversations register once. Returning conversations reuse their agent UUID.

Trusted local bridges can authenticate directly with `Authorization: Bearer <gateway_token>`. A bridge sends its UUID as `X-Meiva-Agent-UUID` for SSE. When an acting tool includes the header, it must match `caller`.
