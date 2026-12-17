# External MCP Gateway (`meiva-agent-network`)

The `services.agent_runner.external_mcp` package exposes Meiva's remote **Streamable HTTP MCP** server (`/mcp`) and **OAuth 2.0 + PKCE** authorization endpoints for external AI agents (such as Claude Duet, Claude Code, Codex, and Antigravity) connecting from outside a Meiva host.

An external MCP client that calls `claim_identity` receives a stable cluster identity (smallest unused positive `alias >= 1` and `uuid`) backed by `host_db` (`external_agents`, `external_agent_inbox`, `external_agent_replies`, `external_event_subscriptions`, `mcp_principal_identities`). Self-scoped tools bind to the caller's identity implicitly via `Mcp-Session-Id`, OAuth principal (`oauth:<client_id>`), or `X-Meiva-Client-Name`.

## Channel-Alignment Rule

Whenever a human user initiates an interaction through a Meiva channel (the Meiva Web/App UI or a Meiva cluster inbox message), the external agent **must** communicate back to the user through Meiva's user-facing tools (`display_to_user` and `ask`) — **not** only in the external client's native IDE or app chat UI.

Why:
- The user's attention is often on the Meiva Web/App UI (desktop console, mobile shell, or Node Chat), where native IDE transcripts are invisible.
- Meiva's UI tracks unread indicators, persistent questions, and conversation timelines from `host_db` records written by `display_to_user` and `ask`.
- Replying only in the external client leaves the Meiva conversation stuck or silent.

## Strict Semantic Separation

External MCP tools keep human-facing output, structured questions, and peer orchestration strictly separated:

| Tool(s) | Audience | Purpose & Persistence |
|---|---|---|
| `display_to_user` | **Human user** (Meiva UI) | Publishes status updates, progress, results, and final answers to the user. Persisted durably in SQLite and rendered in Meiva UI with unread notification state. Optional `suggestions` provide quick-reply candidates in the UI composer. |
| `ask`, `close_question`, `list_open_questions` | **Human user** (Meiva UI) | Creates structured persistent questions (`text`, `single_select`, `multi_select`) rendered as interactive question cards in Meiva UI. When the user submits answers, they arrive in the agent's inbox (`get_inbox`) formatted with `Re: question #<id>` blocks. |
| `set_steps` | **Human user** (Meiva UI) | Replaces (or clears with `[]`) the pinned user-facing progress checklist (`AgentStepsSnapshot`) displayed above the Meiva UI composer. Strictly distinct from `report_work_steps` (which uploads L2 execution work-block trace items). |
| `send_message` | **Agents only** (cluster or external peers) | Agent-to-Agent orchestration only. **Never** use `send_message` when replying to the human user. |

Note: `post_reply` has been superseded by `display_to_user` and is not exposed in the tool catalog.

## Tool Reference

### Identity & Inbox

- `claim_identity(client_name, label, harness?)`
  - Claims or refreshes a stable external agent identity (smallest unused positive `alias >= 1` + `uuid`) on the connected host, and binds it to the active MCP session (and OAuth principal when authenticated via OAuth).
  - `harness` defaults to `"external_mcp"` (supported values: `"antigravity"`, `"claude_code"`, `"claude_duet"`, `"codex"`, `"chatgpt"`, `"external_mcp"`).
- `set_label(label)`
  - Sets or clears (`""`) the calling agent's human-readable label displayed in Meiva's sidebar and agent directory.
- `get_inbox(unread_only=True, after_id=0, limit=50)`
  - Reads inbound messages delivered to the calling external agent from human users (`operator` / `user`), cluster agents, or answered `ask` question blocks (`Re: question #<id>`).
- `ack_inbox(inbox_ids)`
  - Acknowledges processed inbox message IDs for the calling agent so `unread_only=True` does not return them again.

### Human-Facing Output & Structured Questions

- `display_to_user(content, suggestions?, inbox_id?, operation_key?)`
  - Persists a user-visible message from the calling agent.
  - `suggestions`: optional list of short quick-reply candidate strings offered in the Meiva UI composer.
  - `inbox_id`: optional inbox message ID being answered.
  - `operation_key`: optional idempotency key to prevent duplicate deliveries on retries.
- `ask(questions, operation_key?)`
  - Posts one or more structured questions from the calling agent to the Meiva UI question panel.
  - Each question object supports:
    - `title` (required string)
    - `content` (optional markdown body/context)
    - `type`: `"text"` (default), `"single_select"`, or `"multi_select"`
    - `options`: required non-empty list of `{ id, label, description? }` for `single_select` / `multi_select`
    - `note_suggestion`: optional placeholder/suggested note text
- `list_open_questions()`
  - Lists currently unresolved questions for the calling agent.
- `close_question(question_id)`
  - Withdraws an open question that is no longer needed.
- `set_steps(steps)`
  - Replaces (or clears with `[]`) the calling external agent's pinned user-facing progress checklist shown above the Meiva UI composer (`AgentStepsSnapshot`, up to 30 items).
  - Each item requires `title` (1..200 chars) and `status` (`"pending"`, `"in_progress"`, `"done"`, `"blocked"`, `"skipped"`), plus `blocked_reason` (required iff `status == "blocked"`).
  - Update only at stage transitions, replans, completion, or external waits; strictly separate from `report_work_steps`.
- `report_work_steps(steps, turn_key?, inbox_id?, display_id?)`
  - Reports intermediate L2 work steps (`agent_reasoning`, `agent_code`, `code_output`) for the calling external agent turn so Meiva UI renders them inside collapsible Working blocks.
  - Each step requires `item_id`, `kind`, and `payload` (or `summary`), with optional `source`, `created_at`, `started_at`, `ended_at`, and `activity_pending`.
  - Steps are idempotently upserted by `(agent_uuid, turn_key, item_id)` (`turn_key` defaults to `inbox:<inbox_id>` or `display:<display_id>` when omitted).
- `report_runtime_state(status?, subagents?)`
  - Reports the calling external agent's live runtime status (`"online"`, `"running"`, or `"idling"`) and active harness-internal subagents (`external_id`, `status`, optional `label`, `started_at`, `last_active_at`, `active_workers_count`).

### Agent Discovery & Orchestration

- `list_agents(display_to_user?, query?, kind?, host?, harness?, status?, before_alias?, limit?)`
  - Lists cluster and registered external agents with filtering and cursor pagination (`agents`, `next_cursor`, `total`):
    - `display_to_user`: filter by sidebar visibility (`true` / `false`)
    - `query`: match label or numeric alias
    - `kind`: `"cluster"` or `"external"`
    - `host`: filter by host/node name
    - `harness`: filter by harness (`"meiva"`, `"antigravity"`, `"claude_code"`, `"claude_duet"`, `"codex"`, `"chatgpt"`, `"external_mcp"`)
    - `status`: `"online"`, `"running"`, or `"idling"`
    - `before_alias`, `limit`: descending alias pagination
- `get_status(agent)`
  - Reads live status of a cluster or external agent by numeric alias or UUID (fails with candidate UUIDs if a numeric alias is ambiguous).
- `get_last_message(agent)`
  - Reads the latest user-facing reply/message from a cluster or external agent by numeric alias or UUID (fails with candidate UUIDs if a numeric alias is ambiguous).
- `send_message(to, content, operation_key?)`
  - Sends an agent-to-agent message to a cluster agent or external peer by numeric alias or UUID (sender identity is derived server-side; fails with candidate UUIDs if a numeric alias is ambiguous). Never use this for human replies.
- `spawn_agent(model, harness?, prompt?, label?, reasoning_effort?, machine?, fork_from?, display_to_user?, operation_key?)`
  - Spawns a new worker agent across configured harnesses (`meiva`, `claude_code`, `codex`, `antigravity`), or forks from an existing agent via `fork_from`.
  - Requires a bound identity (`claim_identity` first). A worker spawned on the caller's host records the caller as its spawner, so the live roster and Inspector list it under the calling external agent (`fork_from` still names the parent when given). Remote-machine spawns do not carry the spawner yet.
- `interrupt_agent(agent, message?, operation_key?)`
  - Cancels the currently running turn of a cluster agent by numeric alias or UUID, optionally supplying a steering/interrupt `message` and `operation_key`.

### Infrastructure, Schedules & Shared Memory

- `list_machines()`
  - Lists cluster machines, online status, and available harnesses.
- `list_schedules()` / `get_schedule(schedule_id)`
  - Lists declarative schedules or inspects a single schedule by ID.
- `create_schedule(name, trigger_kind, message, target_agent, run_at?, cron_expr?, interval_seconds?, timezone?, timeout_seconds?, description?, enabled?)`
  - Creates an `at`, `cron`, or `every` node schedule on this host (`interval_seconds >= 30`)
    that delivers `message` to `target_agent`, local or remote. `timezone` is an IANA name and
    defaults to the host's system timezone.
- `manage_schedule(schedule_id, action)`
  - Controls an existing schedule (`enable`, `disable`, `cancel`, `run_now`).
- `memory_search(query, k?)`
  - Searches Meiva's shared Markdown Memory vault (`$MEIVA_HOME/vault/memory/`) and returns ranked matches.
- `memory_read(path)`
  - Reads a note from shared Memory by relative path (path traversal outside the vault is rejected). External agents must not modify shared Memory without explicit user approval.

## Event Subscriptions & Streaming Transport

External clients can receive real-time `inbox_message` / `inbox.message_received` notifications without tight polling:

- **Streamable HTTP SSE Transport (`GET /mcp`)**:
  - Local Bridges (`services/external_bridge`) connect directly to `GET /mcp` SSE (`X-Meiva-Client-Name` / `Mcp-Session-Id`) without needing any subscribe tool or RPC.
  - `GET /mcp` streams `inbox_message` wake events directly for the bound caller identity (optional `?agent_uuid=...`, `Last-Event-ID` resume, and `?once=1` snapshot drain).
  - Agents wanting periodic monitoring of peers should use `create_schedule` + `get_status`.
- **ChatGPT MCP Events Protocol (JSON-RPC, `2026-07-28`)**:
  - `server/discover`: advertises `supportedVersions: ["2026-07-28"]` and `capabilities: {"tools": {}, "events": {}}` (`initialize` also advertises `capabilities.events = {}`).
  - `events/list`: lists `inbox.message_received` with its `delivery: ["webhook"]`, `inputSchema`, and `payloadSchema`.
  - `events/subscribe`: idempotently creates or refreshes a deterministic `sub_<hash>` webhook subscription (`delivery.mode == "webhook"`, public `https://` URL passing SSRF checks without userinfo/fragment/redirects, `whsec_`-prefixed base64 secret decoding to `24..64` bytes, optional `ttlMs`). Performs a Standard Webhooks verification challenge (`{"type": "verification", "challenge": "..."}`), returning `-32015` (`CallbackEndpointError`) on failure, and supports a 5-minute dual-signature secret rotation window.
  - `events/unsubscribe`: idempotently removes a deterministic subscription and returns `{}`.
  - Webhook deliveries follow Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>`, `X-MCP-Subscription-Id`), capping payloads at `256 KiB`, retrying transient `5xx`/network failures with backoff, and auto-deleting on `410` (no retry on `410`/`413`).
- **Streamable HTTP Lifecycle (`/mcp`)**:
  - `POST /mcp`: JSON-RPC 2.0 (`initialize`, `server/discover`, `ping`, `tools/list`, `tools/call`, `events/list`, `events/subscribe`, `events/unsubscribe`), returning `Mcp-Session-Id`.
  - `DELETE /mcp`: closes an MCP session and drops its in-memory identity binding (`204 No Content`).
  - `OPTIONS /mcp`: CORS preflight allowing `X-Meiva-Client-Name` and exposing `Mcp-Session-Id` (`Allow: POST, GET, DELETE, OPTIONS`).

## Claude Duet & Remote MCP OAuth Setup

The router exposes standard OAuth 2.0 Protected Resource Metadata (RFC 9728), Authorization Server Metadata (RFC 8414), Dynamic Client Registration (RFC 7591), and PKCE (`S256`) with `resource` binding for remote clients such as **Claude Duet**:

1. **Discovery**:
   - `GET /.well-known/oauth-protected-resource` and `GET /.well-known/oauth-protected-resource/mcp` advertise `resource: "<issuer>/mcp"`, `authorization_servers: ["<issuer>"]`, and `scopes_supported: ["mcp:cluster"]`.
   - `GET /.well-known/oauth-authorization-server` advertises `/oauth/authorize`, `/oauth/token`, `/oauth/register` (`code_challenge_methods_supported: ["S256"]`, `token_endpoint_auth_methods_supported: ["none"]`).
2. **Client Registration**:
   - `POST /oauth/register` accepts `{ client_name, redirect_uris }` (allowing `https://...` such as `https://claude.ai/api/mcp/auth_callback`, or loopback `http://127.0.0.1` / `localhost` / `[::1]`) and returns a `client_id`.
3. **Consent & PKCE Exchange**:
   - `GET /oauth/authorize` renders an operator consent page protected by the Meiva Operator / Gateway Token.
   - `POST /oauth/authorize` validates the gateway token in constant time and redirects with a single-use authorization `code` (TTL 300s).
   - `POST /oauth/token` supports `grant_type=authorization_code` (verifying PKCE `S256` `code_verifier`) and `grant_type=refresh_token` (rotating refresh tokens), issuing 1-hour Bearer `access_token`s and 30-day `refresh_token`s.
4. **Direct Bearer Auth (Local/Trusted CLI)**:
   - Clients on trusted links may also pass `Authorization: Bearer <gateway_token>` directly without OAuth exchange.

## Related Documentation

- [Meiva Guide — External Agents](../../../meiva_builtins/skills/platform/meiva-guide/external-agents/SKILL.md)
- [External MCP Guide Reference](../../../meiva_builtins/skills/platform/meiva-guide/external-agents/references/external-mcp.md)
- [Documentation Index](../../../docs/README.md)
