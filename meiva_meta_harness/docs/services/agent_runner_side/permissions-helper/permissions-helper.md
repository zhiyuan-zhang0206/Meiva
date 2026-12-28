# Permissions Helper — macOS Desktop Automation Daemon

## What is it
The signed Swift app holds Screen Recording and Accessibility grants.
It runs as an independent LaunchAgent for each Meiva home. Desktop and
protected-file skills call it over a Unix socket. A helper reload briefly
interrupts that socket while the Host, web server and agents keep running.

## Updating the helper

Run `meiva permissions status` to compare the installed build record with
the current release. Run `meiva permissions update-helper` to reconcile it.
Start and release activation also check the helper after Host health succeeds,
before sidecars start. See [LaunchAgent ownership, signing and rollback](launchd-and-stable-signing.md).

## Authorization Model

The two grants, the planes they are read on, the helper-owned request
path and what a rebuild does to them moved to their own node: [Permissions Helper — Authorization Model](authorization.md).

## Three Components
- `helper/*.swift` — the Swift daemon (+ `helper/Info.plist`), one executable module that `lifecycle.py`
  compiles and hashes as a whole. Only `main.swift` runs code at the top level; it picks a mode and hands
  over to `Launcher.swift` (`--run`) or `Server.swift` (socket and `dispatch`). Dependencies point one way:
  `Server.swift` calls the operation files (`Sessions`, `Permissions`, `Desktop`, `Capture`, `Indicator`,
  `Input`, `Accessibility`), which share `Wire.swift` and never call the server. A launch without a socket path (no `MEIVA_PERMISSIONS_HELPER_SOCKET`, no argv[1]) exits. Wire method names: `ping` (with `preflight_screen`, `ax_trusted`, and the `*_v1` capability flags), `request_grants`, `screencapture_region`, `click`, `drag`, `type` (the Python client function is named `type_text`, but the wire method sent is `type`), `key`, `scroll`, `ax_window_info`, `ax_tree` (bounded read-only accessibility walk of one window, advertised as `ping.ax_tree_v1`), `ax_act` (press / show_menu / focus / set_value on an element of the latest walk, advertised as `ping.ax_act_v1`; `ping.ax_act_v2` adds reported platform actions and literal text selection), `window_info`, `session_info`. Accessibility-gated methods are explicitly refused when the helper lacks that grant.
- **One instance, enforced before the socket is touched.** `serve()` takes `flock` on `<socket>.lock` (held for the process lifetime, released by the kernel on exit) and then refuses to start while anything still answers on the socket path; both refusals exit 0, which `KeepAlive{SuccessfulExit:false}` reads as deliberate. The order matters: `serve()` must `unlink` a stale file before `bind`, so a second launch that gets that far rewrites the path under the running daemon and orphans its listening fd — every later connect fails with ECONNREFUSED until the machine restarts. Never execute this binary to inspect grants (use `meiva permissions status` or the SDK): even a short-lived stray launch with an unknown flag that inherits `MEIVA_PERMISSIONS_HELPER_SOCKET` does exactly that.
- `wire.py` — typed helper results, explicitly re-exported by `client.py` for existing consumers.
- `client.py` — Python client. Connects to the local cluster helper via Unix socket, each call one line JSON request/response; `PermissionsHelperError` represents unreachable/timeout/remote error. Its `list_dir()` and `read_file()` wrappers expose the whitelisted file operations. `request_grants()` is the wire call above.
- `lifecycle.py` builds and signs the helper, checks the installed artifact,
  and coordinates replacement of this home's LaunchAgent. It refuses foreign
  labels on the same socket and checks Darwin's 103-byte usable socket path
  limit before signing or registration.

## Control overlay and screenshots

On helpers advertising `ping.control_overlay_v1`, call
`overlay_show(label, ttl_seconds=..., scope="screen")` to identify the controller.
The trimmed label must contain 1 to 160 characters. The timeout must be a finite
number from 1 to 3600 seconds. Both accepted scopes, `screen` and `app`, mark
the main display. A renewal updates the same panel and replaces its deadline.
The reply contains `shown`, `window_id` and `expires_in`. `overlay_hide()` reports
whether it hid a visible panel in `hidden`. Expiry and both corner stop paths
also hide the panel. The system capture badge has its own `indicator_stop`.

The main AppKit loop runs as an accessory. The dashed orange panel takes no
focus or pointer events and remains shareable for people observing the Mac.
Window discovery and input targeting skip the helper's own windows. Connections
serialize automation before scheduling it on the main loop, so capture callbacks
can run while a request waits without starting another request.

While the panel is visible, `screencapture_region` requires macOS 14 or later.
ScreenCaptureKit excludes the panel by window ID. If exclusion fails, the
request fails without writing an unfiltered image. With no panel the helper
uses the system capture tool. `screencapture_window` still targets one specific
window. Region coordinates are global logical points. Filtered captures clip to
the visible extent, sample each display in local points at its backing scale and
compose a spanning PNG at the highest participating scale, with transparent gaps.
The result still contains the PNG path and byte count.

## Accessibility element lifetime

`ping.ax_pid_tables_v1` means an unscoped `ax_tree` replaces only the selected
process's element table, including when that process has no window. Scoped
walks add entries. Both scoped queries and `ax_act` resolve the raw ID within
that process. IDs increase across processes for the helper's lifetime. To bound
retained references the helper keeps the 16 most recently walked processes and
up to 8,000 newest entries per process (four maximum-size walks). Terminated
processes are pruned on subsequent AX calls. Refresh the tree after eviction or
a stale result.

## Child sessions across helper restarts

The helper owns one durable child table at `<socket>.children.json` (mode
0600): session name -> PID + kernel process start time. On startup it adopts an
entry only when that PID is live with the exact same start time; a dead or
recycled PID is dropped. `spawn` reuses an adopted child (returning
`reused: true`, its PID and `create_time`), `session_list` and `session_has`
report it, `signal` by name re-checks the recorded identity immediately before
delivering.


An unreadable, malformed or invalid child table never stops the helper: on
startup the helper logs the problem, renames the file to
`<socket>.children.json.corrupt`, starts with an empty table and keeps
serving. `spawn` succeeds only after the table was durably written; a persist
failure returns an error and keeps the in-memory child so a same-helper retry
reuses it. Removal-persist failures are logged loudly. Adopted entries are not
the helper's direct `waitpid` children: only direct children are reaped with
`waitpid`, and an adopted entry is dropped when liveness proves it gone.

The host and permissions helper run as separate launchd jobs. The helper
client connects to the socket selected by the caller's home and port.

## Key Dependencies
- [Tool Calls & Code Execution](../../../../../meiva_harness/agent/graph/docs/tool-calls.md) — skills that drive the desktop call this helper via `meiva_meta_harness.host.permissions_helper.client`
- `meiva_meta_harness/desktop/permissions_helper/__init__.py:update_helper` binds native tools for the CLI and the target release.

## Entry Points
- `meiva_meta_harness/desktop/permissions_helper/lifecycle.py` — bounded build, signing and load implementation behind the bring-up door
- `meiva_meta_harness/desktop/permissions_helper/launchd_job.py` — the launchd job surface (label/plist/`launchctl print` read + parse and replacement guard) imported by lifecycle and by `scripts/host_ops/tcc/helper-signing.py` and `scripts/ci/helper_smoke/signing_smoke.py`
- `meiva_meta_harness/host/permissions_helper/client.py` — Python-side call entry
- `meiva_meta_harness/desktop/permissions_helper/helper/main.swift` — Swift daemon entry
- `scripts/host_ops/tcc/preauth.sh` — read-only helper/TCC diagnostics and manual grant list

## Notes
- macOS only; capability probe `base.host.system.probes.permissions_helper_incapability` (swift/codesign/display).
- Launchd owns helper keepalive. Host diagnostics only observe the helper protocol and job state.

The `drag` wire method takes finite numeric `start_x`, `start_y`, `end_x`, and
`end_y` in logical points. It posts a move, left-button down, twelve dragged
movements at 10 ms intervals, and left-button up. All events are allocated before
any is posted; a local `defer` posts the release after the drag. Boolean and
nonfinite values are rejected. The result carries `start` and `end` point objects.

Mouse buttons/counts/modifier chords and bounded holds are advertised as
`ping.native_input_v1`: [Computer-mcp — native input contracts](../computer-mcp/native-input.md). Desktop-changing
methods stop with `error_code: "user_abort"` while the pointer is parked at the main
display's top-left corner (`ping.corner_failsafe_v1`). The helper marks the window each input
lands on with the system capture badge (`ping.capture_indicator_v1`;
`indicator_stop` ends it: [Computer-mcp — explicit observation frames](../computer-mcp/observation-frames.md)). Clipboard
(`ping.clipboard_v1`): [Computer-mcp — clipboard](../computer-mcp/clipboard.md); held mouse buttons
(`ping.mouse_hold_v1`): [Computer-mcp — mouse hold](../computer-mcp/mouse-hold.md). The
`move`, `cursor_position`, `list_apps`, `list_windows`, `focus_app` and
`screencapture_window` methods use the same single-call JSON transport.

Tests: [Native helper test evidence](native-test-evidence.md).
