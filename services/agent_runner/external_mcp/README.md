# External MCP Gateway (`meiva-agent-network`)

The `services.agent_runner.external_mcp` package exposes Meiva's remote **Streamable HTTP MCP** server (`/mcp`) and **OAuth 2.0 + PKCE** authorization endpoints for external AI agents (such as Claude Duet, Claude Code, Codex, and Antigravity) connecting from outside a Meiva host.

The operator provisions a persistent agent UUID at its ordinary home. Pass that UUID as `caller` on every tool call that acts as the agent. OAuth or a gateway bearer authenticates access. An attached Antigravity client also supplies the current pairing capability.

## Channel-Alignment Rule

Whenever a human user initiates an interaction through a Meiva channel (the Meiva Web/App UI or a Meiva cluster inbox message), the external agent **must** communicate back to the user through Meiva's user-facing tools (`display_to_user` and `ask`) — **not** only in the external client's native IDE or app chat UI.

Why:
- The user's attention is often on the Meiva Web/App UI (desktop console, mobile shell, or Node Chat), where native IDE transcripts are invisible.
- Meiva's UI tracks unread indicators, persistent questions, and conversation timelines from ordinary agent records written by `display_to_user` and `ask`.
- Replying only in the external client leaves the Meiva conversation stuck or silent.

## Strict Semantic Separation

External MCP tools keep human-facing output, structured questions, and peer orchestration strictly separated:

| Tool(s) | Audience | Purpose & Persistence |
|---|---|---|
| `display_to_user` | **Human user** (Meiva UI) | Publishes status updates, progress, results, and final answers to the user. Persisted durably in SQLite and rendered in Meiva UI with unread notification state. Optional `suggestions` provide quick-reply candidates in the UI composer. |
| `ask`, `close_question`, `list_open_questions` | **Human user** (Meiva UI) | Creates structured persistent questions (`text`, `single_select`, `multi_select`) rendered as interactive question cards in Meiva UI. When the user submits answers, they arrive in the agent's inbox (`get_inbox`) as MMH system notes headed `Reply from the human:`, with the question IDs and answers in the body. |
| `set_steps` | **Human user** (Meiva UI) | Replaces (or clears with `[]`) the pinned user-facing steps checklist (`AgentStepsSnapshot`) displayed above the Meiva UI composer. A non-empty list requires a concise `goal` sentence stating what the steps accomplish; the UI shows the goal as the panel header. |
| `send_message` | **Agents only** (cluster or external peers) | Agent-to-Agent orchestration only. **Never** use `send_message` when replying to the human user. |

Note: `post_reply` has been superseded by `display_to_user` and is not exposed in the tool catalog.

## Tool Reference

Tools listed here describe the external connector's behavior. The collaboration
directory, peer-read, peer-action (`send_message`, `spawn_agent`,
`interrupt_agent`), self/UI family (`register_agent`, `set_label`, `get_inbox`,
`ack_inbox`, `display_to_user`, `ask`, `close_question`, `list_open_questions`,
`set_steps`), schedule and shared-memory tools are mounted from the host's
single capability operation table (`host_runtime/capabilities/bindings.py`);
their `inputSchema` and `outputSchema` are generated from the shared strict
contracts in `base/api_contracts/self_capability.py` and its sibling
capability modules, so unknown fields and wrong types fail at the boundary.

### Identity & Inbox

Every self/UI tool below except `register_agent` requires a verified `caller`
UUID (and must agree with `X-Meiva-Agent-UUID` when supplied); a paired
Antigravity caller supplies its current `binding_id` and `cascade_id` and the
pairing header. `register_agent` is refused until the operator provisions the
identity; returning conversations reuse their UUID. Agent rows carry only
`uuid`, `alias`, and `label` — never a harness kind.

- `set_label(caller, label)`
  - Sets or clears (`""`) the calling agent's human-readable label displayed in Meiva's sidebar and agent directory.
- `get_inbox(caller, unread_only=True, after_id=0, limit=50)`
  - Returns `{agent_uuid, messages}`. Each message keeps its ID, sender metadata, operation key, delivery choice (`steer` or `queue`), and timestamps. Its `content` is the text to deliver to the agent.
  - A record-free home has no attached run state, so it returns every row (including `queue` rows) and sends `inbox_message` immediately with the `delivery` field. The external client follows the row's mode: when it sees a `steer` row it processes all pending rows in arrival order at its next tool boundary (earlier `queue` rows included); `queue` rows wait for its turn's end. A paired Antigravity home holds `queue` rows in the host while its bound Cascade reports `running` or `unavailable`, withholds `inbox_hint`, releases every held row together with an arriving `steer` row in arrival order, and releases all held rows once the Cascade reports `idle`.
  - Free human chat is plain text. Question replies, peer messages, schedule fires, watcher and shell notices, and lifecycle updates use the [MMH system note envelope](../../../agent/messages/docs/message-format.md). The first line inside `<system_note>` identifies the input and sender, including a peer's UUID, alias, and label when available.
- `ack_inbox(caller, inbox_ids)`
  - Acknowledges processed inbox message IDs for the calling agent so `unread_only=True` does not return them again.

### Human-Facing Output & Structured Questions

- `display_to_user(caller, content, suggestions?, inbox_id?, operation_key?)`
  - Reuse the operation key to retrieve the original publication.
  - A paired Antigravity caller can specify its current `binding_id` and `cascade_id`.
    Supply the proved `native_key` with the matching `inbox_id` to claim that
    turn's public final. Independent updates keep their own operation keys.
  - Persists a user-visible message from the calling agent.
  - `suggestions`: optional list of short quick-reply candidate strings offered in the Meiva UI composer.
  - `inbox_id`: optional inbox message ID being answered.
  - `operation_key`: optional idempotency key to prevent duplicate deliveries on retries.
- `ask(caller, questions, operation_key?)`
  - Posts one or more structured questions from the calling agent to the Meiva UI question panel.
  - Each question object supports:
    - `title` (required string)
    - `content` (optional markdown body/context)
    - `type`: `"text"` (default), `"single_select"`, or `"multi_select"`
    - `options`: required non-empty list of `{ id, label, description? }` for `single_select` / `multi_select`
    - `note_suggestion`: optional placeholder/suggested note text
- `list_open_questions(caller)`
  - Lists currently unresolved questions for the calling agent.
- `close_question(caller, question_id)`
  - Withdraws an open question that is no longer needed.
- `set_steps(caller, goal, steps)`
  - Replaces (or clears with `[]`) the calling external agent's pinned user-facing steps checklist shown above the Meiva UI composer (`AgentStepsSnapshot`, up to 30 items).
  - A non-empty list requires `goal` (1..200 chars, a concise natural-language sentence stating what the steps accomplish), which the UI shows as the panel header; clearing with `steps=[]` takes no goal.
  - Each item requires `title` (1..200 chars) and `status` (`"pending"`, `"in_progress"`, `"done"`, `"skipped"`). Describe waits in the title.
  - Update at stage transitions, replans, completion, or external waits.

### Agent Discovery & Orchestration

- `list_agents(display_to_user?, query?, before_alias?, limit?)`
  - Lists peers with `uuid`, `alias`, and `label`. Bearer authentication is sufficient for this read. Each field accepts null and a null limit uses 100.
  - Search trims the query and matches an exact stored UUID or decimal alias or a case-insensitive label substring.
  - Use `next_cursor` as `before_alias` for the next page. `total` counts eligible rows after applying the cursor and before applying the limit. A cursor excludes rows tied at its alias and rows with a null alias. A truncated page ending at a null alias has no continuation.
- `get_status(agent)`
  - Returns the peer row and its status (`running`, `idling`, or `unavailable`)
    by numeric alias or UUID (fails with candidate UUIDs if a numeric alias is
    ambiguous). An attached Antigravity home reads its bound app's live status
    once on demand; a failed or timed-out read returns `unavailable`.
    Bearer authentication is sufficient and no `caller` is accepted. The strict
    schema rejects unknown fields and wrong types; the peer row carries only
    `uuid`, `alias`, and `label`.
- `get_last_message(agent)`
  - Returns the peer row and its latest reply text by numeric alias or UUID (fails with candidate UUIDs if a numeric alias is ambiguous).
    Bearer authentication is sufficient and no `caller` is accepted; unknown
    fields and wrong types are rejected by the strict schema, and the peer row
    carries only `uuid`, `alias`, and `label`.
- `send_message(caller, to, content, operation_key?, delivery?)`
  - Sends an agent-to-agent message to a cluster agent or external peer by numeric alias or UUID (sender is identified by a verified `caller`; fails with candidate UUIDs if a numeric alias is ambiguous). Every send is appended to the target's pending queue in arrival order. `delivery` is optional: `steer` (the default when omitted) also asks a running turn to take all pending messages together at its next tool-call boundary, while `queue` only enqueues for the next steer or turn end; an idle target starts one turn with its pending queue either way. It is a strict capability row: unknown fields, wrong types and unknown `delivery` values are rejected, and the result carries the peer row (`uuid`, `alias`, `label`), `delivered: true`, and the inbox id. Never use this for human replies.
- `spawn_agent(caller, model, harness?, prompt?, label?, reasoning_effort?, machine?, fork_from?, display_to_user?, operation_key?)`
  - Spawns a new worker agent across configured harnesses (`meiva`, `claude_code`, `codex`, `antigravity`), or forks from an existing agent via `fork_from`. `caller` is required and verified (header agreement plus a known agent); strict schema validation rejects unknown fields and wrong types.
  - A worker spawned on the caller's host records the caller as its spawner, so the live roster and Inspector list it under the calling external agent (`fork_from` still names the parent when given, and is omitted from the result when absent). Remote-machine spawns carry the spawner through the node peer call; their result `uuid` may be `null`.
- `interrupt_agent(agent, message?, operation_key?)`
  - Requests interruption by alias or UUID. It is a strict callerless capability row (bearer authentication, no `caller`; peer rows use only `uuid`, `alias`, `label`). If the turn cannot be stopped, the supplied `message` is queued; without a message a running turn is cancelled.

### Infrastructure, Schedules & Shared Memory

- `list_machines()`
  - Lists cluster machines, online status, and available harnesses. It is a
    strict capability row (bearer authentication, no `caller`) returning
    `machines` rows with `name`, `status`, `local`, and `harnesses`.
- `list_schedules()` / `get_schedule(schedule_id)`
  - Lists node schedules or inspects a single schedule by ID. Unknown fields, wrong types and
    non-positive IDs are rejected.
- `create_schedule(name, trigger_kind, message, target_agent, run_at?, cron_expr?, interval_seconds?, timezone?, timeout_seconds?, description?, enabled?, caller?)`
  - Creates an `at`, `cron`, or `every` node schedule on this host (`interval_seconds >= 30`)
    that delivers `message` to `target_agent`, local or remote. `timezone` is an IANA name and
    defaults to the host's system timezone. Pass `caller` to attribute creation to an external agent;
    the caller must name a known agent (UUID or numeric alias) and agree with `X-Meiva-Agent-UUID`
    when supplied.
- `manage_schedule(schedule_id, action)`
  - Controls an existing schedule (`enable`, `disable`, `cancel`, `run_now`).
- `memory_search(query, k?)`
  - Searches Meiva's shared Markdown Memory vault (`$MEIVA_HOME/vault/memory/`) and returns ranked
    matches; `k` is 1 through 50 and defaults to 5.
- `memory_read(path)`
  - Reads a note from shared Memory by a clean relative path (absolute paths, traversal, backslashes
    and symlinks outside the vault are rejected). External agents must not modify shared Memory
    without explicit user approval.

## Event Subscriptions & Streaming Transport

External clients can receive real-time `inbox_message` / `inbox.message_received` notifications without tight polling. Use the notification to wake the client and read the agent-facing text through `get_inbox`; the payload carries the row's `delivery` choice. A client that sees a `steer` row processes all pending rows in arrival order at its next tool boundary; `queue` rows wait for its turn's end:

- **Streamable HTTP SSE Transport (`GET /mcp`)**:
  - Antigravity senders connect to `GET /mcp` with the agent UUID,
    `binding_id`, and the `X-Meiva-Client-Pairing` header. The stream hints that the
    ordinary inbox changed. Pull and ACK supply the same binding and the selected Cascade.
  - Record-free clients stream `inbox_message` via `GET /mcp` for a required `?agent_uuid=...` or `X-Meiva-Agent-UUID`. Both must agree when supplied together. Supports `Last-Event-ID` resume and `?once=1` for a snapshot drain.
  - Agents wanting periodic monitoring of peers should use `create_schedule` + `get_status`;
    each status read is on demand, not a stored or peer-synced status. An attached
    Antigravity home publishes summary metadata only in `local_agent_summary` and its
    `agent_summary` sync event, with no status field.
- **ChatGPT MCP Events Protocol (JSON-RPC, `2026-07-28`)**:
  - `server/discover`: advertises `supportedVersions: ["2026-07-28"]` and `capabilities: {"tools": {}, "events": {}}` (`initialize` also advertises `capabilities.events = {}`).
  - `events/list`: lists `inbox.message_received` with its `delivery: ["webhook"]`, `inputSchema`, and `payloadSchema`.
  - `events/subscribe`: idempotently creates or refreshes a deterministic `sub_<hash>` webhook subscription (`delivery.mode == "webhook"`, public `https://` URL passing SSRF checks without userinfo/fragment/redirects, `whsec_`-prefixed base64 secret decoding to `24..64` bytes, optional `ttlMs`). Performs a Standard Webhooks verification challenge (`{"type": "verification", "challenge": "..."}`), returning `-32015` (`CallbackEndpointError`) on failure, and supports a 5-minute dual-signature secret rotation window.
  - `events/unsubscribe`: idempotently removes a deterministic subscription and returns `{}`.
  - Webhook deliveries follow Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<b64>`, `X-MCP-Subscription-Id`), capping payloads at `256 KiB`, retrying transient `5xx`/network failures with backoff, and auto-deleting on `410` (no retry on `410`/`413`).
- **Streamable HTTP Lifecycle (`/mcp`)**:
  - `POST /mcp`: JSON-RPC 2.0 (`initialize`, `server/discover`, `ping`, `tools/list`, `tools/call`, `events/list`, `events/subscribe`, `events/unsubscribe`).
  - `DELETE /mcp` acknowledges transport closure (`204 No Content`).
  - `OPTIONS /mcp`: CORS preflight allowing `X-Meiva-Agent-UUID` and exposing `Mcp-Session-Id` (`Allow: POST, GET, DELETE, OPTIONS`).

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
   - Clients on trusted links may also pass `Authorization: Bearer <gateway_token>` directly. If a tool call includes `X-Meiva-Agent-UUID`, it must agree with `caller`.

## Related Documentation

- [Meiva Guide — External Agents](../../../meiva_builtins/skills/platform/meiva-guide/external-agents/SKILL.md)
- [External MCP Guide Reference](../../../meiva_builtins/skills/platform/meiva-guide/external-agents/references/external-mcp.md)
- [Documentation Index](../../../docs/README.md)
