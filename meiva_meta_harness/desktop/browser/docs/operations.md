# Shared browser operations

The [shared browser owner](../../../docs/services/agent_runner_side/browser/browser/browser.md)
describes Chrome custody, the shared MCP upstream, native probes and teardown.
The [in-daemon MCP client](../../../../meiva/mcps/docs/mcps.md) owns client dispatch;
the operating choices below do not redefine either component.

- **One browser unit**: the `browser` unit always hosts the Chrome MCP Unix socket service as a
  child (`meiva_meta_harness/desktop/browser/mcp_companion.py`) on the shared Chrome MCP socket derived
  from `--meiva-home` and `--cdp-port` (`base.paths.chrome_mcp_socket`): it starts with the Chrome
  keeper loop, stops with it (SIGTERM, then kill after the shutdown ceiling), and a dead child
  makes the unit exit non-zero so launchd respawns both; an adopted Chrome is untouched.
  A machine installs one `browser` launchd unit and no separate `browser-mcp` sidecar.
- **Profile**: the dedicated profile at `$MEIVA_HOME/chrome-profile/` starts empty and
  is separate from the daily Chrome profile; the user signs it in once. An existing profile
  directory is never overwritten or cleared.
- **Capability and readiness:** consult the [browser gating owner](../../../docs/services/agent_runner_side/browser/browser/gating.md).
  On macOS, a waiting session
  needs the service account's active GUI login and readable login Keychain;
  resolve the reported prerequisite instead of unlocking or editing the profile
  through an agent. A host opts out by not installing the `browser` launchd
  unit.
- **Service-owned — don't start Chrome by hand**: the `meiva-browser`
  session is the single owner of the CDP port and `$MEIVA_HOME/chrome-profile/`. A
  manually-launched Chrome on that profile takes the singleton profile lock, so
  the daemon's Chrome forwards-then-exits and the session dies — service
  ownership cannot be inferred from a successful `/json/version`
  alone. The browser probe binds the listener to this home's profile and process
  identity; see the shared browser owner above for orphan reconciliation. The daemon guards the collision: `main()` probes the CDP
  port first and refuses with a clear message rather than exec'ing a second
  Chrome into the lock. To (re)take service ownership, stop the squatter and let
  launchd revive the session once the port is free. When the squatter
  is one of *ours* (a Chrome left outside the session by a `SingletonLock`
  handoff), `meiva_meta_harness/desktop/browser/orphan.py` names it by this cluster's
  `--user-data-dir`, so there is no pid hunt. A Chrome on some other
  profile is deliberately left alone — it cannot be positively identified as ours,
  and the user's own browser is the thing that must never be killed — so that
  one is still quit by hand.
- **Browser lifetime**: Chrome runs separately from the keeper. Restarting the sidecar
  reattaches to the live managed profile. When Chrome exits, the keeper starts
  Chrome with the same profile and Chrome applies its own startup settings.
- **Page TTL survives restarts**: every page the agents' browser calls create has a
  record (owner, deadline, 24h default `page_lifecycle.DEFAULT_PAGE_TTL_SECONDS`) in
  `<home>/run/browser-pages.json`, keyed by CDP target id and written at creation
  so a daemon restart (every cluster update, every
  upstream `chrome-devtools-mcp` death) loses none. The record is the basis for
  closing; the `Meiva #<uuid>` tab group only checks that the user has not taken the
  page (a page that was in its owner's group and no longer is stays open and loses its
  record). The first sweep runs 30 s after the daemon starts; sweeps run every 10
  minutes and close every recorded page past its deadline, re-check it on a fresh read
  right before the close, and count the close only when the target is gone. A page in
  an agent group with **no** record is never recorded or closed: a Chrome restart
  leaves the restored tabs unrecorded and open, and the user closes them. If Chrome's
  tabs cannot be re-read before a close, the whole sweep ends. Read-only
  checks in the `browser-mcp` log: `N page(s) sit in an agent tab group with no ledger
  record` (the leak size; they are left alone), `TTL sweep closed page <target>
  (<origin>) for agent <id>` (the sweep working), `could not read Chrome's tabs and
  tab groups` (WARNING: nothing was closed), `could not close page ... (failure N)`
  (WARNING, rate-limited).
- **Upstream health and restarts**: the daemon exits (the root restarts it, every agent's
  browser connection reconnects) only for a stop or update, or when the upstream
  `chrome-devtools-mcp` is judged unusable (`UpstreamGuard`, `mcp_upstream.py`):
  the upstream process or connection is gone (at once); 3 watchdog pings in a row unanswered
  (ping every 30 s, 10 s timeout, retries 10 s apart: a wedge is found within at most 80 s
  of the last answered ping); a call that hit the 180 s read timeout while none of the up
  to 3 probes after it (10 s apart, at most 50 s, the watchdog's own policy) is answered.
  A slow call (a slow navigation, lighthouse, a trace) whose upstream still answers fails
  alone with `UpstreamCallTimeoutError` and nobody else notices; repeated slow calls do not
  end the generation while the pings still answer. With 1.6.0, pings are still answered promptly during a long navigation, a
  lighthouse audit or a `wait_for`. Every end logs `daemon exiting: <reason>` and
  emits the `browser_mcp_exit` event (`reason`: `stopped`, `upstream_exited`,
  `probes_unanswered`, `call_timeout_unanswered`); count restarts
  by reason there, `stopped` being the expected update/stop. The upstream resolves the
  pinned `chrome-devtools-mcp@<pin>` entry JS from the local npm cache (installing it once
  into `<npm-cache>/meiva-upstream/` when missing) and launches `node <entry.js>` directly
  so no resident `npm exec` parent process sits in memory; an install that hangs on the
  registry ends by the connect timeout.
- **Selected pages survive restarts**: each agent's selected page is saved as a CDP target id
  in `<home>/run/browser-selected-pages.json` whenever it changes (a page the agent
  created, or a tab it merely selected, matched to its target by URL). The agent's first call
  after a daemon restart finds that target in the new upstream's listing and re-selects it;
  a target that is gone (or a Chrome restart, which renews every target id) or whose URL is
  shared by another tab is dropped and the agent starts page-less, as before. A restored
  selection gives no right to close the page: only the records of the page ledger do. Log
  lines: `restored as <page>` / `selection is dropped`. A transient failure (`list_pages`
  erroring, `tab_state` timing out) also clears the saved selection, and moving the selection
  clears the old page before the new one is identified: wrong-page restores are worse than a
  lost selection, so this is deliberately conservative. A `new_page` that times out but is
  still created by the upstream afterwards leaves a page with no record, which the TTL sweep
  never closes (the safe direction of leak).
- **First login is the user's job**: the headed window opens on the host's
  desktop; **you** sign into the target sites (e.g. Google / Xiaohongshu) once — the
  agent does not (and cannot) log in for you. The dedicated profile persists the
  session across restarts.
- **Profile isolation**: `$MEIVA_HOME/chrome-profile/` is separate from your daily
  Chrome profile (isolated cookie jar; signing it into Google does not evict your
  daily profile's sessions). It holds real logins — any agent on the host acts as
  those identities, so log in only what is needed; use a separate account for
  hardest isolation.
- **Display**: needs a real display (fine on a macOS desktop host); the Chrome
  window is visible on that host's screen.
- **Verification is manual**: live-browser use (driving a real site) is checked by
  hand, like the other real-MCP-server integrations — not in CI.


## Launch flags

The `browser` and `computer-mcp` launchd units take what they need from their
command line; none of them loads a home's `.env` or a configuration-plane settings
class.

- `browser`: `--meiva-home`, `--cdp-port` (default 9222, the fixed `browser` port),
  `--chrome-profile`, `--chrome-binary` (else the platform default) and the required
  `--machine-name`, which it hands on to its in-unit `browser-mcp` child. It no longer takes
  `--mcp-socket`: the child listens on `chrome_mcp_socket(home, cdp_port)`.
- `computer-mcp`: `--meiva-home`, `--socket` and `--machine-name`; the rendered spec
  supplies `--machine-name` and the two home environment variables. The computer
  socket and audit database use `MEIVA_HOME`.

The in-unit `browser-mcp` child takes `--meiva-home`, `--cdp-port`, `--socket` and
`--machine-name` from `browser`'s companion launch line.

`--machine-name` is the host's `host.json` `node`
([`meiva_meta_harness/desktop/sidecar_launch.py`](../../sidecar_launch.py)). It is
required and must be non-blank: a `browser` or `computer-mcp` unit without it
fails at argument parsing before anything spawns, and `browser` hands the same
flag on to its `browser-mcp` child.

The `meiva.host.<node>.sidecar.browser` LaunchAgent plist is rendered by
`host_deploy` from the unit-spec table and always carries `--machine-name <node>`
in its `ProgramArguments`; a browser spec cannot be built without a non-blank
machine name, and `computer-mcp` carries the same flag. The renderer replaces
old hand-written sidecar plists, and the final migration re-renders them.

The units are long-lived: a deploy flips `<host_home>/current` and restarts
them with the arguments in their rendered unit spec.

Every other tunable is a constant in the module that uses it: the CDP and
permissions-helper ports (`base.host.env.port_table.FIXED_PORTS`), the MCP call
timeout (`mcp_socket_bridge.CONNECT_TIMEOUT_S`, 60s), the page TTL and
the computer-use windows (`meiva_meta_harness.desktop.computer.config.COMPUTER_USE_CONFIG`).
External harnesses launch the staged `meiva-mcp-bridge --kind browser`.
The bridge receives its daemon socket in the launch environment.

## Socket protocol

The Unix socket accepts newline-delimited JSON. `ping` answers during
upstream initialization so a watchdog can distinguish a living supervisor
from one that failed to bind. `status` reports upstream readiness separately.

Each client socket serializes requests. A request may reconnect when
connection setup fails, when its writer was closed before the first write,
or when the daemon explicitly rejects it before forwarding. A failure
after write starts leaves the outcome unknown and surfaces to the caller.
No desktop sidecar presents a credential to the host.

## Cross-machine forwarding (`host` parameter)

Both `browser-mcp` and `computer-mcp` advertise an optional `host` string
argument on every tool (`base.api_contracts.host.desktop_mcp`). Omitting
`host`, or passing the local unit's `--machine-name`, strips `host` and
executes locally with zero extra hops. Passing a remote machine name forwards
the request through the local Host's owner-only (`0600`) desktop peer socket
and the authenticated `:18282` `POST /peer/desktop-mcp` peer RPC route.
Both sidecars resolve the peer socket from the Host home (`MEIVA_NODE_HOME`).
`base.paths.desktop_peer_socket` uses `<host_home>/run/desktop-peer.sock`
with a short-path fallback for long Host home paths.

- Unknown or unreachable hosts fail explicitly and never fall back to local
  execution.
- Remote calls carry `source_host` (recorded in `computer_action` audit
  attributes and logged by `browser-mcp`) and forbid nested `host` arguments.
- `computer.snapshot` and `chrome.take_screenshot` with `filePath` persist
  on **both** hosts (up to 20 MiB):
  - `computer.snapshot` keeps the target host's `snapshot_path(agent_id, stamp, home)`
    file and writes the same `stamp` under the caller's `snapshot_path(...)`,
    returning `"path"` (local) and `"remote_path"` (target copy).
  - `chrome.take_screenshot(filePath=P)` maps caller `$HOME` / `~/` paths to
    the target host's `$HOME` (preserving shared absolute paths such as
    `/tmp/...`), falls back to `<target_home>/logs/browser/screenshots/` when
    unwritable, keeps the target copy, and writes the caller copy to `P`.
    Without `filePath`, screenshots below Chrome's 2 MB threshold stay inline.
- `chrome.upload_file` stages regular files (up to 20 MiB) inside a private
  `0700` directory on the target host and removes the staging directory
  immediately after the call.
