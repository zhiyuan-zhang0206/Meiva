# External model MCP

Meiva serves two separate Streamable HTTP model surfaces, each with its own
credentials and principals.

## Cloud Personal Agent MCP

Public HTTPS `/mcp` uses OAuth 2.0 with PKCE. Register a client through
`/oauth/register`, then sign in through `/oauth/authorize` with the Meiva
Host token to approve `mcp:cluster` access (the consent form asks only for
the token; API callers may still pass an explicit `agent_uuid` on
`POST /oauth/authorize` to bind the client to a provisioned Agent). After
consent, `/oauth/token` exchanges the code or refresh token. OAuth discovery
remains at `/.well-known/oauth-protected-resource`,
`/.well-known/oauth-protected-resource/mcp`, and
`/.well-known/oauth-authorization-server`. Trusted operators can continue to
use their Host bearer on `/mcp`.

Registration needs no login, so the Host keeps at most 100 clients that nobody
approved yet; while that many wait, `/oauth/register` answers 503. Each
registration first removes the ones that have waited for a day. Approved clients
are neither counted nor removed. A `redirect_uri` is printable ASCII, at most 2048
characters long, and has no user name, password or fragment. Metadata that cannot
be used gets 400 with `invalid_client_metadata`. A body that is not
`application/json` gets 422, and `OPTIONS` gets 405, so a page of another origin
cannot register a client.

`mcp:cluster` is the only scope. The consent page shows it and the token response
names it, whatever scope the client asked for.

A refresh token is worth one new pair of tokens; a second request with it gets
`invalid_grant`, also while the first is still being answered.

The Host answers 413 to a request body over 16 MiB on every route, because it
reads the body before it checks the login.

Pass the authorized UUID as `caller` for tools that act as the Agent.
`get_inbox` reads pending messages and `ack_inbox` marks them consumed.
`GET /mcp` streams coalesced Inbox hints, including a hint at the start of
each connection. An OAuth client bound to a provisioned Agent uses that Agent
UUID for its stream; an unbound OAuth client or Host bearer needs
`?agent_uuid=...` or `X-Meiva-Agent-UUID`.

New and migrated clients default to `pull-only`. The host stores the
`wakeable` capability per OAuth client. Only a wakeable client bound to a
provisioned Agent can register `events/subscribe` callbacks for its own Agent.
`events/list` describes `inbox.message_received`. Callback registration
verifies a public HTTPS endpoint with the Standard Webhooks challenge and
supports secret rotation. `events/unsubscribe` removes the client's
subscription, also when the callback's host no longer resolves.

The Host resolves a callback host before each verification and delivery, refuses
it when any address is not public, and connects only to the addresses it just
checked. `Host`, the TLS name and the certificate check keep the callback's own
name. One exchange takes at most 30 seconds. A delivery makes up to three
attempts, also when the name server gives no address, and ends with the reply's
status line; of a verification's reply the Host reads the first 64 KiB, and only
when it is not compressed. `external_mcp_allow_fake_ip_webhooks` is for a Host behind a local proxy
that answers DNS with fake addresses from `198.18.0.0/15`. The Host then
sees only the fake address, and the proxy picks the real one: **with this
option, a domain that points into a private network is not filtered.**

The webhooks of one subscription are delivered in order, and subscriptions do not
wait for each other. At most 100 wait behind the one under way; further ones are
dropped, and their messages stay in the Inbox.

A consumption ACK writes to the Agent's Inbox. A successful webhook or pull
leaves the item pending for ACK.

Nothing on a host can observe a Cloud Personal Agent, so its status is always
`unavailable`. The host records in `host.db` when the Agent last acted as itself:
a tool call that names it as `caller`, a webhook subscribe or unsubscribe, or
opening its stream. `get_status` and the web roster return that time as
`last_seen_at`. A read without a caller, such as `list_agents`, is no contact.

## Local Bridged MCP

`/mcp/local` serves the Claude Code, Codex and Antigravity sessions of the
Host's own machine, from that
[machine only](../../../docs/conventions/data/reachability-and-credentials.md#a-browser-on-this-computer-needs-no-login). All of them use one machine token,
`<host_home>/local-mcp.token` (mode 0600), which the Host writes on its first
start. They run as the same OS user, so a token per Agent would add no
isolation: a session's identity is its binding, passed as `caller`.

`claim_identity` takes the harness, the session's native ID and a label. The
first claim creates the Agent and its workspace, and binds the session, in one
`host.db` transaction; a repeated claim returns the same Agent. The surface is
stateless: it issues no session ID, so a Host restart needs no reconnect. Tools
that act as an Agent are refused until its session has claimed it.

A session the Host runs already is an Agent, and one native session belongs to
one Agent. A claim that names it is refused with that Agent's UUID, and the
Agent uses its Meiva SDK instead.

The registry exposes the collaboration tools, `display_to_user`, `get_inbox`
and `ack_inbox`. The machine's [Bridge](../../external_bridge/README.md)
delivers messages and projects the session over `/bridge/v1` with the same
token.

### Shared Chrome

The `browser` sidecar adds `chrome_*` tools to `/mcp/local`. The claimed UUID
owns the Chrome page and tab group. Use the [shared Chrome](../../../meiva_builtins/mcps/docs/chrome/chrome.md)
for web pages. Reserve headless browsers for isolated, signed-out or test
pages. Never open another window, connect to a debugging port or use the
client's own browser or extension.

### Desktop apps

The `computer-mcp` sidecar independently adds `computer_*` tools. Use them for
desktop apps when a CLI or API cannot do the job. Avoid built-in computer use.
Prefer `computer_ax_tree` and `computer_ax_act` to pixel clicks, then call
`computer_release_control` when finished. Omit `host` to work locally or pass
the same fleet host on each call, including release. MeivaPermissionsHelper
owns macOS permissions and shows the control overlay. The daemon coordinates
[control leases](../../docs/services/agent_runner_side/computer-mcp/observation-frames.md)
between Agents.

### Desktop tool discovery and calls

`initialize`, `server/discover` and `claim_identity` describe only the configured
services. The Host requests both lists concurrently, with a five-second limit
per service. During startup it retries discovery within that limit. If a
daemon is unavailable or returns an invalid catalog, the Host uses its last
successful list, or omits that service until the next successful listing.
Reconnect a client that only lists tools at startup.

Each tool requires the active session's `caller`. The Host sends that UUID as
`agent_id` to the selected daemon over its Unix socket and returns the MCP
result unchanged, including images. It waits up to 60 seconds for a reply and
never replays an action after a lost reply. Check the outcome before repeating
an action. Public `/mcp` exposes neither desktop service.

## Collaboration

Use `display_to_user` for durable human-facing updates and final answers,
`ask` to present persistent structured questions, and `set_steps` to maintain
the Agent's visible checklist. Use `send_message` for agent-to-agent
communication. Self tools derive their caller authorization from the
surface's principal and use strict shared request and result schemas.

See the [capability reference](../../../meiva_builtins/skills/platform/meiva-guide/external-agents/references/capability-reference.md)
for the shared operation contracts, and the [Bridge documentation](../../external_bridge/README.md)
for the Bridge daemon.
