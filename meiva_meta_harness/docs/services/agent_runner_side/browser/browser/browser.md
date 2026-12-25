# Browser — Headed Chrome Reuse Service

## What is it
A shared headed Chrome management service on each host — a three-component architecture that enables one Chrome instance to be reused by all agents, replacing the previous N-fold memory waste of each agent spawning its own Chrome.

**Role**: runs as the `browser` launchd sidecar
(`meiva.host.<node>.sidecar.browser`); `host_deploy` renders and installs its
plist from the unit-spec table (with `--machine-name <node>`) and reloads the
unit. The `browser`
unit always hosts the shared `chrome-devtools-mcp` upstream as its in-unit
`browser-mcp` child on the Chrome MCP socket derived from the home and CDP port;
there is no standalone `browser-mcp` sidecar.

## Core Responsibilities
- **Shared Chrome instance**: `daemon.py` launches a headed Chrome in its own session (`start_new_session=True`) with a CDP remote-debugging port and a dedicated persistent profile, or adopts this cluster's already-running Chrome across a daemon restart, keeping the `browser` sidecar alive while Chrome runs and exiting 0 on `SIGTERM` without terminating Chrome.
- **Browser readiness and identity use CDP and process evidence**: at launch the daemon probes the CDP port (`cdp_reachable`, `our_chrome_holds_port`, `cdp_unreachable`): it adopts our healthy Chrome, refuses a foreign holder, reaps and relaunches our wedged Chrome (`orphan.reap_cluster_chrome`), or launches on a free port. On macOS the daemon waits in `macos_readiness.wait_for_browser_startup_readiness` for the GUI session and Keychain and logs `meiva-browser DEGRADED: <reason>` while waiting.
- **Browser liveness and restart**: the browser unit keeps running while Chrome does; when Chrome disappears the unit exits non-zero. The in-unit `browser-mcp` child has the same lifetime: child death exits the browser unit non-zero. launchd's `KeepAlive` restarts the unit, which adopts a still-healthy Chrome and starts a fresh child. A `SingletonLock` handoff can leave an orphan Chrome after the session exits; the daemon's launch sweep reaps it by profile.
- **Shared MCP upstream**: `mcp_daemon.py` shares one `chrome-devtools-mcp` across agents. It keeps no console session in Chrome and presents no credential to the host.
- **MCP process composition**: [Browser MCP process composition](process-composition.md) owns the captured image and run loop; Chrome and MCP requests use CDP and the Unix socket and need no database.
- **Invariants**: serial lock (machine-wide, one browser operation at a time, no interleaving of multi-step sequences) + per-agent page affinity (each agent remembers its own current page; page-scoped calls first re-select before forwarding, so A's click won't land on B's tab) + bounded page lifetime (every page this stack creates carries a hard TTL deadline — 24h default, `renew_page` extends at most 24h per call — kept in a per-home ledger file keyed by CDP target id so it survives a daemon restart; the record, written at creation, is the basis for closing; the `Meiva #<uuid>` tab group only checks that the user has not taken the page, see [tab groups](tab-groups.md))
- **Upstream failure**: one connection attempt per daemon process. An upstream judged unusable ends the in-unit MCP child after cleanup; the browser unit exits non-zero and launchd's `KeepAlive` restarts it. The judgement is `UpstreamGuard` (`mcp_upstream.py`) and tolerates a busy upstream: a closed connection is dead at once; the watchdog pings every 30 s (10 s timeout) and declares death only after 3 unanswered pings in a row, the later ones 10 s apart, so a wedge that starts right after an answered ping is found within 80 s (`ProbePolicy.worst_case_s`); a call that reaches the 180 s read timeout is followed by the watchdog's probes (up to 3 pings, 10 s apart, at most 50 s), fails alone with `UpstreamCallTimeoutError` when one is answered and ends the process when none is. Repeated slow calls whose pings answer each fail alone without ending the generation. chrome-devtools-mcp 1.6.0 keeps answering pings during a long navigation, a lighthouse audit or a `wait_for`, since its protocol layer is not behind the tool mutex. Every end of a generation logs `daemon exiting: <reason>` and emits `browser_mcp_exit` with reason `stopped | upstream_exited | probes_unanswered | call_timeout_unanswered`. Internal reconnect is not attempted. The page TTL records and the agents' selected pages survive the restart: the records live in `<home>/run/browser-pages.json` and the replacement daemon reconciles them with Chrome's tabs on its first sweep (30 s after start), so a restart (every cluster update, every upstream death) loses no deadline; the selection is saved as a CDP target id in `<home>/run/browser-selected-pages.json` and restored on the agent's first call (the target must still exist and be the only tab with its URL; otherwise it is dropped), granting no right to close the page.
- **In-daemon MCP client**: `meiva_meta_harness/entrypoints/mcp_server.py` dispatches `"shared": "browser"` to `meiva/mcps/browser.py` without a bridge subprocess. `mcp_wrapper.py` remains a stdio entry for callers that request it (including external CLI harnesses), using a stdlib-only newline-delimited JSON-RPC bridge in `mcp_socket_bridge.py` with no `mcp` or `pydantic` imports so each wrapper stays lightweight in RSS; raw arguments pass straight through and the upstream validates them. `mcp_socket_bridge.py` shares socket framing and retry code with the computer wrapper; browser sets its own rejection and close policies. P1 safety change: write/drain errors surface without retry because delivery may be unknown and a browser action could repeat.
- **Timeout ownership**: socket links and the daemon take a timeout reader (`CONNECT_TIMEOUT_S`); link construction does not read the value, and the reader survives reconnects.
- **Strongly-typed line protocol**: `protocol.py` defines `Request`/`Response` (`OkResponse | ErrResponse`, discriminated by `ok`) TypedDict wire types and `RESPONSE` reader used by `routing/wire_server.py` and `page_lifecycle.py`. Tool results use the MCP camelCase names (`isError`, `structuredContent`), which `meiva.mcps` parses. The Rust desktop external-link opener's `new_page` request and response acceptance are pinned to the shared fixture `tests/browser_mcp_daemon/fixtures/browser_mcp_protocol.json`.

The browser unit, its in-unit browser MCP companion, Chrome, and the
Chrome DevTools MCP upstream use their process table recipes. Chrome runs in
its own session and survives browser-unit shutdown.

## Gating
See [Browser Service Gating](gating.md). Per-agent tab groups: [tab-groups](tab-groups.md).

## Key Dependencies
- [MCP Server System](../../../../../../meiva/mcps/docs/mcps.md) — `chrome-devtools-mcp` is the upstream
- Launchd unit (`browser`; plist rendered and installed by `host_deploy` from the unit-spec table with `--machine-name <node>`) — one unit owns Chrome and its in-unit MCP child; `KeepAlive` restarts the unit when Chrome or the child exits; CDP and profile/process checks distinguish our supervised Chrome from an orphan holding the port or another unit's browser

## Entry Points
- `meiva_meta_harness/desktop/browser/daemon.py` — Chrome launch, configured by its unit's flags ([launch flags](../../../../../desktop/browser/docs/operations.md#launch-flags)); `browser_incapability()` refuses machines lacking display/Chrome/npx
- `meiva_meta_harness/desktop/browser/mcp_daemon.py` — shared MCP upstream (in-unit child)
- `meiva_meta_harness/desktop/browser/mcp_wrapper.py` — per-agent MCP bridge
- `meiva_meta_harness/desktop/mcp_socket_bridge.py` — socket client shared by browser and computer wrappers
- `meiva_meta_harness/desktop/browser/protocol.py` — line-protocol types for the browser-mcp Unix socket server
- `meiva_meta_harness/desktop/browser/orphan.py` — identify + reap a Chrome on this cluster's profile that left the session tree (called from the browser daemon's launch, `meiva_meta_harness/desktop/browser/daemon.py`)
- `meiva_meta_harness/desktop/browser/probe.py` — CDP/identity checks used by the daemon's launch guard (`cdp_unreachable`, `our_chrome_holds_port`)

## Notes
- **The profile is also how a probe knows the browser is ours**: CDP exposes no field we control — measured, `/json/version` carries only browser/protocol/UA/V8/WebKit strings plus a per-launch websocket uuid, and `DevToolsActivePort` is written only when the port is auto-assigned — so `probe.py` reuses `orphan.py`'s `--user-data-dir` token and adds the half a profile match alone cannot give: the identified Chrome must hold the LISTEN socket on the CDP port. Existing is not owning; on a box with two localhost namespaces our Chrome can be alive with a dead DevTools endpoint while a relayed one answers. The probe asks the question in BOTH directions — the walk direction above, plus a listener-first direction that reads the global TCP table for the pid owning the LISTEN socket and asks whether THAT pid is ours (by the walk, or by its own argv). Either may win; the listener-first arm exists because the walk direction alone has blind spots (an unreadable argv, a failed socket read) that would misread our own listener as a foreign occupant.
- **Chrome custody is keyed by profile**: a Chrome that left the supervised session on a `SingletonLock` handoff still carries this cluster's `--user-data-dir`, so `orphan.reap_cluster_chrome` selects it by that token and kills its process tree. The browser daemon calls it at launch when its CDP endpoint is wedged (`reap_and_launch`); there is no periodic healthcheck, and launchd's `KeepAlive` restarts the sidecar when the process exits.
- **The macOS readiness wait logs on change**: `wait_for_browser_startup_readiness` logs `meiva-browser DEGRADED: <reason>; waiting before Chrome launch and retrying every 5s` when the reason changes or 300 s have passed since the last report.
- **Chrome teardown reaches Chrome by profile, not by process tree**: killing the `meiva-browser` session cannot reach a Chrome that left the tree on a `SingletonLock` handoff, so `orphan.py` identifies and kills it by this cluster's own `--user-data-dir`. Identification, the argument it cannot select the user's browser, scope and ordering: [Browser teardown custody](../browser-teardown.md)
- The browser runs wherever its launchd unit is installed; `browser_incapability()` (`base/host/system/probes.py`) refuses a host without display, Chrome or npx
- Chrome profile is persistent, retaining login state
- **No business database dependency**: CDP, the Unix socket and the JSON ledgers under `<home>/run` are the service's state; no SQLite database is opened.

Profile provisioning and user remedies are in [browser operations](../../../../../desktop/browser/docs/operations.md).
