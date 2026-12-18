# External Runtime Bridge

Standalone client bridge connecting an attached local coding runtime
(currently Antigravity, with extension points reserved for Claude Code and
Codex) to a remote or local Meiva node purely over Streamable HTTP MCP.

No local `agent-host`, `host_db`, Postgres, or Redis process is required on the
machine running the external runtime.

## Architecture

- [`core/`](core/__init__.py): Provider-agnostic bridge coordinator
  - [`McpStreamableClient`](core/mcp_client.py): Streamable HTTP JSON-RPC +
    `Last-Event-ID` SSE wake listener (`initialize`, `register_agent`,
    `get_inbox`, `ack_inbox`, `display_to_user`, `ask`, `report_work_steps`).
  - [`TranscriptProjector`](core/projector.py): Incremental byte-offset tailer
    that parses raw lines through `AttachedRuntimeAdapter.parse_transcript_rows`
    and normalizes them with shared `entries_to_work_steps`.
  - [`ExternalBridgeService`](core/service.py): Coordinates SSE wake delivery,
    inbox acknowledgements, L2 `report_work_steps` uploads, and final reply
    fallback. A named inbox event fetches that unread item through
    `get_inbox`, including IDs at or below the ACK cursor. Startup, reconnect
    and inbox events without an ID read above the cursor. The bridge submits
    the server-composed `content` to the attached runtime.
  - [`BridgeStateStore`](core/bridge_state.py) & [`launchd`](core/launchd.py):
    Atomic JSON cursor state and the macOS `io.meiva.bridge.<provider>.<agent_id>`
    LaunchAgent, rendered by the one unit renderer `render_unit_plist`
    (`services/agent_runner/host_deploy/plist.py`).
- [`providers/`](providers/registry.py): Adapter registry implementing
  [`AttachedRuntimeAdapter`](../../base/lm/harness/session/attached.py)
  - [`providers/antigravity/`](providers/antigravity/adapter.py): Delivers
    wakes via Antigravity local Connect RPC (`SendUserCascadeMessage`) and
    parses `transcript_full.jsonl` using the same Antigravity parser as the
    managed record reader. The Antigravity provider owns desktop endpoint
    discovery, status reads, and the Connect send payload. When the app is
    closed, discovery checks again every 30 seconds. On a Connect RPC
    failure, the bridge can rediscover a dynamic endpoint and retry the
    same payload once with the same client message ID. If both sends fail,
    the bridge exits before submitting later inbox items. With ACK after
    delivery, the failed item remains unread for the next bridge run.

## Usage

Run directly for a local Antigravity conversation (pass `--from-end` when attaching to an active conversation to skip historical transcript lines):

```bash
python -m services.external_bridge \
  --provider antigravity \
  --mcp-url https://meiva.example.com/mcp \
  --token-file ~/.config/meiva/mcp-token \
  --session-id <antigravity-conversation-id> \
  --state-dir ~/.local/state/meiva-bridge/agy-1 \
  --label "Antigravity conversation" \
  --from-end
```

Install a macOS LaunchAgent (`io.meiva.bridge.<provider>.<agent_id>.plist`) and
optionally bootstrap/kickstart it immediately with `--load`. The unit starts like
the host and its sidecars: the interpreter behind the installing venv runs
`~/.meiva/host/bin/node_entry.py --module services.external_bridge`, which
resolves the host's `current` release at every start. Fleet cutover and rollback
discover the installed bridge plists that target this host home and reload them
with the other release units. The deployer checks for a fresh launchd PID from the
selected release and checks that the bridge entry module imports. Acceptance
requires no desktop app or network connection and does not monitor the bridge
after startup. Old releases are pruned only after a verified cutover commits.

Installing requires a deployed Meiva host. On a host, run the install through
its release entrypoint:

```bash
~/.meiva/toolchains/python/bin/python3.12 ~/.meiva/host/bin/node_entry.py \
  --home ~/.meiva/host --module services.external_bridge -- \
  --provider antigravity \
  --mcp-url https://meiva.example.com/mcp \
  --token-file ~/.config/meiva/mcp-token \
  --agent-alias 12 \
  --label "AGY #12" \
  --session-id <antigravity-conversation-id> \
  --state-dir ~/.local/state/meiva-bridge/agy-12 \
  --from-end \
  --install-launchd \
  --load
```

Use `--agent-uuid` or `--agent-alias` to attach to an existing Meiva agent. A new bridge registers with its label and saves its UUID in its state directory. The bridge uses `X-Meiva-Agent-UUID` for wake events.

Without `--load`, `--install-launchd` writes the plist and prints the exact
`launchctl bootout` / `bootstrap` / `kickstart -k` command for `gui/<uid>/<label>`.

See [External MCP README](../agent_runner/external_mcp/README.md) for server
endpoints and the `report_work_steps` contract.

### Ordinary attached Antigravity home

An ordinary attached home uses the target extension in `db/schema.sql`. Apply
the operator's migration with the old consumer and its supervisor stopped.
Register the verified ordinary identity, Cascade, full record, and pairing
verifier in the agent's database. Each replacement requires a new pairing
capability and binding ID. Store the pairing capability in a private file on
the app host. Keep the sender state directory when restarting the sender.

Run the bridge under the approved local supervisor with `--agent-uuid`,
`--binding-id`, `--pairing-file`, `--session-id`, `--transcript-path`,
`--ls-address`, `--state-dir` and the normal `--mcp-url` and bearer token.
Use the CSRF token of the exact app endpoint. This sender waits for native
admission evidence, records acceptance, and ACKs the same ordinary inbox
item. If the app admission is uncertain, stop and reconcile the send slot
against the selected Cascade before any manual repair. Replacing a binding
requires the previous consumer and its in-flight app sends to be quiescent.
