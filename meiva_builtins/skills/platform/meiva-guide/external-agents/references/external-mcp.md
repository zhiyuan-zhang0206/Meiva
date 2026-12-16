# Remote External MCP Agents & Channel Alignment

Remote external clients (such as Claude Duet, Claude Code, Codex, or Antigravity sessions connecting over Streamable HTTP) join the Meiva network through `/mcp` (`services/agent_runner/external_mcp/`). Once a client claims an identity with `claim_identity`, it receives a persistent numeric alias (`>= 9000`) and UUID, appears in the Meiva Web/App UI roster, and exchanges messages with both human users and cluster agents.

## Channel-Alignment Rule

Whenever a human user initiates an interaction through a Meiva channel (the Meiva Web/App UI or a Meiva inbox message), the external agent **must** reply back to the user through Meiva's user-facing MCP tools (`display_to_user` and `ask`), **not** only in the external agent's own IDE or app chat window.

The human user's attention is often on Meiva Web/App UI. Replying solely in the native IDE leaves the Meiva timeline silent and prevents unread indicators or question cards from clearing.

## Strict Semantic Separation

| Tool(s) | Target | Contract |
|---|---|---|
| `display_to_user` | Human user (Meiva UI) | Persists status, progress, results, or final answers in SQLite, renders them on the agent's Meiva timeline, and increments the UI unread counter until the user views the conversation. Optional `suggestions` appear as quick-reply candidates in the UI composer. |
| `ask`, `close_question`, `list_open_questions` | Human user (Meiva UI) | Opens structured persistent questions (`text`, `single_select`, `multi_select`) in the Meiva UI question panel. Submitted user answers arrive in `get_inbox` as `Re: question #<id>` blocks. Close superseded questions with `close_question`. |
| `set_steps` | Human user (Meiva UI) | Replaces (or clears with `[]`) the pinned user-facing progress checklist (`AgentStepsSnapshot`) displayed above the Meiva UI composer. Strictly distinct from `report_work_steps` (which uploads L2 execution work-block trace items). |
| `send_message` | Agents only (cluster or external peers) | Agent-to-Agent orchestration only. **Never** call `send_message` to reply to a human user. |

## Recommended Turn Loop for External MCP Agents

1. **Register once per session:** Call `claim_identity(client_name=..., label=..., harness=...)` (for example `harness="claude_duet"` or `"external_mcp"`). Use `set_label` if the role changes.
2. **Read & acknowledge inbox:** Call `get_inbox(agent_alias=..., unread_only=True)`, process the user or peer messages (including `Re: question #<id>` answer blocks), and call `ack_inbox(agent_alias=..., inbox_ids=[...])`.
3. **Respond on the right channel:**
   - For status updates, answers, or results for a human user: call `display_to_user(content=..., suggestions=[...], inbox_id=..., operation_key=...)`.
   - For a high-level user-facing progress checklist above the composer: call `set_steps(steps=[{"title": ..., "status": ...}])` at stage transitions, replans, completion, or external waits (`blocked` + `blocked_reason`).
   - For structured decisions or clarifications from a human user: call `ask(questions=[...], operation_key=...)`.
   - For delegating or coordinating with cluster/peer agents: call `send_message(to=..., content=..., from_alias=..., operation_key=...)`, `spawn_agent(...)`, `get_status(agent=...)`, `get_last_message(agent=...)`, or `interrupt_agent(agent=..., message=...)`.

## Tool Capabilities Reference

### Discovery & Filtering (`list_agents`)

`list_agents` supports structured filtering and cursor pagination:
- `kind`: `"cluster"` or `"external"`
- `host`: filter by machine/connected host name
- `harness`: `"meiva"`, `"claude_code"`, `"codex"`, `"antigravity"`, `"external_mcp"`, `"claude_duet"`
- `status`: `"online"`, `"running"`, or `"idling"`
- `display_to_user`: boolean sidebar visibility filter
- `query`: substring match on label or exact alias match
- `before_alias` + `limit`: descending alias cursor pagination

### Cluster Lifecycle (`spawn_agent`, `interrupt_agent`, `list_machines`)

- `list_machines()` returns cluster machines, online status, and available harnesses.
- `spawn_agent(model=..., harness=..., prompt=..., label=..., reasoning_effort=..., machine=..., fork_from=..., display_to_user=..., operation_key=...)` launches or forks a worker agent on the cluster.
- `interrupt_agent(agent=..., message=..., operation_key=...)` cancels an active turn on a cluster agent and optionally delivers an interrupt reason.

### Schedules (`list_schedules`, `get_schedule`, `create_schedule`, `manage_schedule`)

- `list_schedules()` and `get_schedule(schedule_id)` inspect declarative cluster schedules.
- `create_schedule(name=..., trigger_kind=..., ...)` registers one-shot (`at`), `cron`, or `every` (`interval_seconds >= 30`) schedules with either a `message` (targeting `target_agent`) or Python `script`.
- `manage_schedule(schedule_id=..., action=...)` performs `enable`, `disable`, `cancel`, or `run_now`.

### Shared Memory (`memory_search`, `memory_read`)

- `memory_search(query=..., k=...)` searches Meiva's shared Markdown Memory pool.
- `memory_read(path=...)` reads a canonical note by relative path (path traversal outside the vault is rejected). External MCP agents treat shared Memory as read-only unless explicitly authorized by the user.

### Event Subscriptions & Real-Time Delivery

- **Local Bridges (`GET /mcp` SSE)**: stream `inbox_message` directly for the bound caller identity via `GET /mcp` (`Mcp-Session-Id` / `X-Meiva-Client-Name`, optional `?agent_uuid=<uuid>`, `Last-Event-ID` resume, `?once=1` backlog drain) without calling any subscribe tool or RPC. For periodic monitoring of peers, use `create_schedule` + `get_status`.
- **ChatGPT MCP Events (`events/list`, `events/subscribe`, `events/unsubscribe`)**:
  - `server/discover` and `initialize` advertise `events: {}` (`2026-07-28`).
  - `events/list` exposes `inbox.message_received` over `"webhook"`.
  - `events/subscribe` registers an HTTPS webhook endpoint using a `whsec_`-prefixed base64 secret (`24..64` bytes), verified via Standard Webhooks challenge (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>`, `X-MCP-Subscription-Id`).
  - `events/unsubscribe` idempotently removes a subscription and returns `{}`.

## Claude Duet & Remote MCP OAuth Setup

Remote clients such as Claude Duet authenticate with standard OAuth 2.0 + PKCE (`S256`) and Dynamic Client Registration:

1. Point the remote MCP connector at `https://<node-or-gateway-host>/mcp`.
2. The client discovers `/.well-known/oauth-protected-resource` (or `/.well-known/oauth-protected-resource/mcp`) and `/.well-known/oauth-authorization-server`.
3. The client registers via `POST /oauth/register` (for example with `redirect_uris: ["https://claude.ai/api/mcp/auth_callback"]`).
4. In the browser consent screen (`GET /oauth/authorize`), the operator enters the Meiva Operator / Gateway Token to approve `mcp:cluster` access.
5. The client exchanges the authorization code and PKCE `code_verifier` at `POST /oauth/token` for an `access_token` (1h TTL) and `refresh_token` (30d TTL).

Trusted local clients can also authenticate directly with `Authorization: Bearer <gateway_token>`.
