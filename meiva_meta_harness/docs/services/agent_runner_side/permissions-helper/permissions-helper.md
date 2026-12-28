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
  `Input`, `BackgroundInput`, `Accessibility`), which share `Wire.swift` and never call the server. A launch without a socket path (no `MEIVA_PERMISSIONS_HELPER_SOCKET`, no argv[1]) exits. Wire method names: `ping` (with `preflight_screen`, `ax_trusted`, and the `*_v1` capability flags), `request_grants`, `screencapture_region`, `click`, `drag`, `type` (the Python client function is named `type_text`, but the wire method sent is `type`), `key`, `scroll`, `ax_window_info`, `ax_tree` (bounded read-only accessibility walk of one window, advertised as `ping.ax_tree_v1`), `ax_act` (press / show_menu / focus / set_value on an element of the latest walk, advertised as `ping.ax_act_v1`; `ping.ax_act_v2` adds reported platform actions and literal text selection), `bg_click`, `bg_type` and `bg_key` ([background input](#background-input), advertised as `ping.bg_input_v1`), `window_info`, `session_info`. Accessibility-gated methods are explicitly refused when the helper lacks that grant.
- **One instance, enforced before the socket is touched.** `serve()` takes `flock` on `<socket>.lock` (held for the process lifetime, released by the kernel on exit) and then refuses to start while anything still answers on the socket path; both refusals exit 0, which `KeepAlive{SuccessfulExit:false}` reads as deliberate. The order matters: `serve()` must `unlink` a stale file before `bind`, so a second launch that gets that far rewrites the path under the running daemon and orphans its listening fd — every later connect fails with ECONNREFUSED until the machine restarts. Never execute this binary to inspect grants (use `meiva permissions status` or the SDK): even a short-lived stray launch with an unknown flag that inherits `MEIVA_PERMISSIONS_HELPER_SOCKET` does exactly that.
- `wire.py` — typed helper results, explicitly re-exported by `client.py` for existing consumers.
- `client.py` — Python client. Connects to the local cluster helper via Unix socket, each call one line JSON request/response; `PermissionsHelperError` represents unreachable/timeout/remote error, and its subclasses `UserAbortError` and `BackgroundRefusedError` carry the two replies with an `error_code`. Its `list_dir()` and `read_file()` wrappers expose the whitelisted file operations. `request_grants()` is the wire call above.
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
uses the system capture tool, and ends it and fails when it takes more than 15 seconds. `screencapture_window` still targets one specific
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

## Background input

On helpers advertising `ping.bg_input_v1`, three methods act on one window (`pid` + `window_id` from
`list_windows`) while it stays in the background. They use documented API only. They never move the
pointer, bring an app forward or fall back to foreground input; a caller that wants the foreground
calls `focus_app` and the ordinary methods itself.

| Method | Fields | What it does | Reply |
|---|---|---|---|
| `bg_click` | `x`, `y` in logical points from the window's top-left corner; optional `expected_width`, `expected_height`, `size_tolerance` (1 by default) | Accessibility hit test, then `AXPress` on the element or its nearest pressable ancestor, at most eight levels up and never the window itself | `pressed`, `unanswered` when the app did not answer in time (the press may have run), `role` and `label` of the pressed control |
| `bg_type` | `text`, 1 to 2048 Unicode code points, without control characters other than line breaks and tabs | One key press per code point, sent to the process; a line break (CRLF counts as one) and a tab are the real Return and Tab keys | `posted`, the number of key presses |
| `bg_key` | `key`, a virtual keycode other than a modifier key; optional `modifiers`, `shift` and `alt` only | One key press sent to the process | `posted_key`, `modifiers` |

Every reply also has `pid`, `window_id` and `frontmost_changed`. An app may bring itself forward when it
handles an action, and the helper cannot prevent that; the field describes the moment right after the
action. macOS gives no receipt for keys sent to a process, so the keyboard replies say `posted`: check
the window afterwards.

Keys are sent to a process (`CGEvent.postToPid`), and the process gives them to whichever of its windows
has its focus when they arrive. macOS offers no way to address a window or to make the check and the
delivery one step. The helper therefore checks before every key press that the window is still its app's
focused window, that the app is running and that the user has not stopped it. A key that was already sent
can still arrive after the focus moved. When a check fails after the first key, the reply is an ordinary
error, `bg_type stopped after N of M key presses: <why>`, or `user_abort` for the corner fail-safe.

One request takes at most 8 seconds. When they are up it ends with an ordinary error. A single
accessibility call waits at most 2 of them; when it stays unanswered while there is time left, the request
goes on without that answer and may be refused, for example as `window_ambiguous` or `not_focused_window`.

A reply with `error_code: "background_refused"` (`BackgroundRefusedError` in Python) means nothing was
pressed or sent, so another way is safe to try. Its message is `background_refused/<reason>: <hint>`:

| Reason | When |
|---|---|
| `window_gone` | The window is closed, minimized or on another Space, or its app quit, also when that happens during the request |
| `window_changed` | Its size differs from the expected one by more than the tolerance, or it moved or was resized during the request; a window that only moved before the request is found where it is |
| `window_ambiguous` | Not exactly one accessibility window has this window's frame (to 1 point), or another window of the app shares that frame |
| `covered_by_same_app` | The element under the point, or one passed on the way up to a pressable one, is a sheet or belongs to another window, a sheet or a menu of the same app |
| `ax_unavailable` | A Chromium-based app refused to turn on accessibility and shows no tree: no window, or nothing but the window at the point. Chrome refuses as well but always shows its tree, so it is clicked like any other app |
| `no_press_action` | No element at the point, or nothing pressable there (a canvas, a text field) |
| `element_disabled` | The element, or one passed on the way up, is disabled; what is around it is not tried |
| `not_focused_window` | Keyboard only: the window is not confirmed as its app's focused window |
| `unsupported_app` | Keyboard only: a Chromium, Electron, CEF or Mac Catalyst app, or one whose `Info.plist` cannot be read |
| `unsupported_input` | A well-formed request for something this path does not do: a point outside the window, text that is empty, too long or has other control characters, a modifier key as `key`, or the modifier `cmd` or `ctrl` |

A malformed request (a field that is missing, unknown, of the wrong type or out of range, or a modifier
that does not exist), a missing grant, an app that did not answer in time and an action that failed after
it was attempted are ordinary errors without that code. No error carries the text of `bg_type`. The corner fail-safe and the
Accessibility gate apply as they do to foreground input. The capture badge goes on the target window,
not on whichever window is on top at that place.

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
A request line may have at most 64 MiB; a longer one closes its connection. When a client leaves
before a reply, the requests it had already sent after that one are not run.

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

The `type` wire method takes `text`, at most 16,384 Unicode code points, for whatever has the keyboard
focus; a longer one is refused and nothing is typed. No error carries the text. One key event delivers about
20 UTF-16 units and drops the rest without an error, so the text is sent as key presses of at most
that much, never cutting a code point. As in `bg_type`, a line break (CRLF counts as one) and a tab are
the real Return and Tab keys: a field that submits on Return submits at each line break. The presses
carry no modifiers, whatever the user is holding. The corner fail-safe is checked before each press; a
stop in the middle leaves the text sent so far. `typed` in the reply counts the characters of the whole
text, and an empty text presses nothing.

A key press, move or scroll while Meiva holds a mouse button leaves the modifiers of that hold down and
carries them, as on a real keyboard. A key press of one of those modifiers itself, by its left or right
key, is refused: its release would let go of the held one. `mouse_up` and `mouse_release_all` do that.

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
