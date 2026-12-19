# Shared browser operations

The [shared browser owner](../../../docs/agent_runner_side/browser/browser/browser.md)
describes Chrome custody, the shared MCP upstream, native probes and teardown.
The [in-daemon MCP client](../../../../meiva/mcps/docs/mcps.md) owns client dispatch;
the operating choices below do not redefine either component.

- **One browser unit**: the `browser` unit always hosts the Chrome MCP Unix socket service as a
  child (`services/desktop/browser/mcp_companion.py`) on the shared Chrome MCP socket derived
  from `--home` and `--cdp-port` (`base.paths.chrome_mcp_socket`): it starts with the Chrome
  keeper loop, stops with it (SIGTERM, then kill after the shutdown ceiling), and a dead child
  makes the unit exit non-zero so the supervisor respawns both; an adopted Chrome is untouched.
  A machine installs one `browser` launchd unit and no separate `browser-mcp` sidecar.
- **Profile source — fresh vs. seeded from your daily Chrome**: the dedicated
  profile is normally created empty, so the agent signs in to every site itself.
  `services/desktop/browser/profile.py:ensure_browser_profile` can instead seed it by
  **copying your daily Chrome profile** (macOS `~/Library/Application Support/Google/Chrome`,
  Linux `~/.config/google-chrome`) into `$MEIVA_HOME/chrome-profile/` when the profile is
  still absent **and** a human is at the TTY. Copying
  hands the agent your full logged-in identity (cookies, sessions, saved
  passwords, signed-in accounts) so it acts as you without a re-login — a security
  trade-off, so it is opt-in behind an explicit confirmation and the default is a
  fresh profile. The copy excludes lock/socket files (`Singleton*`) and
  regenerable caches, reports its size first, and refuses while Chrome is still
  running (copying live SQLite risks a corrupt import — quit Chrome and retry).
  **Guardrails**: any existing profile directory is never touched, including an
  empty or partial first copy (idempotent across restarts; prod's multi-GB logged-in
  profile survives every restart); non-interactive
  paths never prompt and
  always take the fresh default; a host with no daily Chrome degrades silently to
  fresh. Its caller was the first-start host convergence of the legacy cluster
  lifecycle CLI, which was retired; nothing in the tree calls it now.
- **Capability and readiness:** consult the [browser gating owner](../../../docs/agent_runner_side/browser/browser/gating.md).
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
  the next root health round revive the session once the port is free. When the squatter
  is one of *ours* (a Chrome left outside the session by a `SingletonLock`
  handoff), `services/desktop/browser/orphan.py` names it by this cluster's
  `--user-data-dir`, so there is no pid hunt. A Chrome on some other
  profile is deliberately left alone — it cannot be positively identified as ours,
  and the operator's own browser is the thing that must never be killed — so that
  one is still quit by hand.
- **Browser lifetime**: the profile and its logins survive every restart of the
  `meiva-browser` session. The stop, restart and destroy verbs that chose whether to
  keep the detached Chrome process (and swept owned Chrome processes outside the
  recorded session tree) belonged to the legacy cluster lifecycle CLI, which was retired.
- **Tabs survive a recorded stop**: `session_restore.record_for_stop` records the
  open tabs to `<home>/run/browser-session.json` before the browser is signalled
  (its caller was the retired legacy stop verb), and the next launch of the
  browser daemon relaunches Chrome with
  `--restore-last-session`, re-applies the recorded pins and tab groups, and
  reports `browser session: restored N/M tabs; pin/group reapplied K/J`. `K/J`
  counts the recorded pins and grouped tabs that are **in place**, not the ones
  this pass changed — Chrome restores some of them itself, and a run that
  repaired nothing would otherwise report `0/J` for a correct layout and read
  as a failure. A crash
  never restores. The ledger holds URLs,
  titles, pins and group titles only — never cookies, tokens or headers. Do not
  reach for Chrome's "continue where you left off" preference instead: measured
  on Chrome 156 it restores an incomplete set and drops grouped tabs
  ([browser session restore](browser-session-restore.md)).
- **Page TTL survives restarts**: every page the agents' browser calls create has a
  record (owner, deadline, 24h default `page_lifecycle.DEFAULT_PAGE_TTL_SECONDS`) in
  `<home>/run/browser-pages.json`, keyed by CDP target id and written at creation
  (isolated-context pages too), so a daemon restart (every cluster update, every
  upstream `chrome-devtools-mcp` death) loses none. The record is the basis for
  closing; the `Meiva #<id>` tab group only checks that the user has not taken the
  page (a page that was in its owner's group and no longer is stays open and loses its
  record). The first sweep runs 30 s after the daemon starts and closes nothing; later
  sweeps run every 10 minutes and close a page only when two consecutive sweeps found it
  due, re-check it on a fresh read right before the close, and count the close only when
  the target is gone. A page in an agent group with **no** record is neither adopted
  nor closed; the exceptions are a one-time migration of the pages in agent groups when the
  daemon starts with no ledger file (first run; deleting the file asks for it again;
  migrated pages are closed only by the sweep, never by an agent's release), and the
  inheritance of a record by the single restored page with the same owner and URL after
  a Chrome restart (only when no recorded page survived). If Chrome's tabs cannot be
  re-read before a close, the whole sweep ends. Read-only
  checks in the `browser-mcp` log: `page ledger migration adopted page ...` (once, first
  run), `page ledger passed the record of gone page ...` (after a Chrome restart), `N
  page(s) sit in an agent tab group with no ledger record` (the leak size; they are left
  alone), `TTL sweep closed page <target> (<origin>) for agent <id>` (the sweep working),
  `could not read Chrome's tabs and tab groups` (WARNING: nothing was closed), `could not
  close page ... (failure N)` (WARNING, rate-limited).
- **Upstream health and restarts**: the daemon exits (the root restarts it, every agent's
  browser connection reconnects) only for a stop or update, or when the upstream
  `chrome-devtools-mcp` is judged unusable (`UpstreamGuard`, `mcp_upstream.py`):
  the upstream process or connection is gone (at once); 3 watchdog pings in a row unanswered
  (ping every 30 s, 10 s timeout, retries 10 s apart: a wedge is found within at most 80 s
  of the last answered ping); a call that hit the 180 s read timeout while none of the up
  to 3 probes after it (10 s apart, at most 50 s, the watchdog's own policy) is answered; or
  3 read timeouts within 30 minutes, successful calls in between not resetting the count
  (back-to-back: at most 3 x (180 + 10) = 570 s after the first; a pattern that stays
  under the limit blocks every agent at most 2 x 190 = 380 s per 30 minutes, since a
  timed-out call holds the serial lock for the whole read timeout). A single
  slow call (a slow navigation, lighthouse, a trace) whose upstream still answers fails
  alone with `UpstreamCallTimeoutError` and nobody else notices. Measured against 1.6.0
  (2026-11-12): pings are answered within 0.12 s during a 40 s navigation, a 40 s
  lighthouse audit and a 20 s `wait_for`. Every end logs `daemon exiting: <reason>` and
  emits the `browser_mcp_exit` event (`reason`: `stopped`, `upstream_exited`,
  `probes_unanswered`, `call_timeout_unanswered`, `call_timeouts_repeated`); count restarts
  by reason there, `stopped` being the expected update/stop. The upstream is started with
  `npx -y chrome-devtools-mcp@<pin>`, which resolves the package over the network when the
  npm cache lacks it; a start that hangs on the registry ends by the connect timeout.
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
command line; none of them loads a home's `.env` or a `base.config` settings
class.

- `browser`: `--home`, `--cdp-port` (default 9222, the fixed `browser` port),
  `--chrome-profile`, `--chrome-binary` (else the platform default) and the required
  `--machine-name`, which it hands on to its in-unit `browser-mcp` child. It no longer takes
  `--mcp-socket`: the child listens on `chrome_mcp_socket(home, cdp_port)`.
- `computer-mcp`: `--home`, `--socket` and `--machine-name`.

The in-unit `browser-mcp` child takes `--home`, `--cdp-port`, `--socket` and
`--machine-name` from `browser`'s companion launch line.

`--machine-name` is the host's `host.json` `node`
([`services/desktop/sidecar_launch.py`](../../sidecar_launch.py)). It is
required and must be non-blank: a `browser` or `computer-mcp` unit without it
fails at argument parsing before anything spawns, and `browser` hands the same
flag on to its `browser-mcp` child.

The installed `io.meiva.host.<node>.sidecar.browser` LaunchAgent plist must
carry `--machine-name <node>` in its `ProgramArguments`. `host_deploy` preflight
and activation refuse an installed `browser` plist missing a non-blank
`--machine-name`, naming the plist and the missing flag before restarting any
service, instead of letting launchd respawn a unit that exits at argument
parsing. Add the flag to the installed plist by hand; this repository has no
sidecar plist renderer yet.

The units are long-lived: a deploy flips `<host_home>/current` and restarts
them with the arguments their plist already carries.

Every other tunable is a constant in the module that uses it: the CDP and
permissions-helper ports (`base.host.env.port_table.FIXED_PORTS`), the MCP call
timeout (`routing.mcp_socket_bridge.CONNECT_TIMEOUT_S`, 60s), the page TTL and
the computer-use windows (`services.desktop.computer.config.COMPUTER_USE_CONFIG`).
The per-agent stdio wrappers (`mcp_wrapper.py`) take their socket from their
launch environment.

## Socket and runner routing

The Unix socket accepts newline-delimited JSON. `ping` answers during
upstream initialization so a watchdog can distinguish a living supervisor
from one that failed to bind. `status` reports upstream readiness separately.

Each client socket serializes requests. A request may reconnect when
connection setup fails, when its writer was closed before the first write,
or when the daemon explicitly rejects it before forwarding. A failure
after write starts leaves the outcome unknown and surfaces to the caller.
The Chrome stdio wrapper and the SSH route use this framing.

No desktop sidecar presents a credential to the host. The browser daemon keeps no
console session in the managed Chrome (the gateway-session cookie injector read a
gateway URL and cluster secret that no host unit carries, against a login the host
does not serve, and was deleted), and remote Chrome resolves only `ssh://<alias>`
targets from `remote_hosts.toml`: `meiva://<machine>` is refused, as computer-use
refuses it, because no host serves the old gateway's runner directory or
`/browser/rpc`. A desktop surface that needs the host calls its local listener with
the host-local token that `host.json` names as `local_token_file`.

Remote uploads stay staged while Chrome can still read the selected file.
The target gives an upload a ten-minute retention window and retains up to
32 outstanding uploads to cap disk consumption at 256 MiB. Each RPC
carries up to 8 MiB of file bytes. This limit bounds base64 transfer and the
authenticated request body. The target browser executor manages upload
staging and removes stale directories on startup. The caller saves outputs
with directory descriptors that prevent symlink substitutions. An SSH upload
session expires remotely after ten minutes and sweeps older residue on
the next upload.
