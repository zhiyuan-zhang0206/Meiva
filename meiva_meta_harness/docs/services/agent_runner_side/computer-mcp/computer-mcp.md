# Computer-mcp — computer-use executor

## What it is
The executor layer of the computer-use capability. One
per-machine daemon (the `meiva_meta_harness/desktop/computer` module family: `mcp_daemon.py`,
`execute.py`, `batch.py`, `ocr/text.py`, `screen.py`, and `errors.py`; installed as the
`computer-mcp` launchd sidecar) sits between agents and the desktop:

- every action executes through the signed permissions helper
  (`meiva_meta_harness.desktop.permissions_helper`), the only process holding the macOS TCC
  screen-recording / accessibility grants — no new code path touches
  CGEvent / screencapture directly;
- independent callers can observe the desktop and operate different apps
  concurrently. The daemon serializes each caller's local actions to keep
  that caller's observations and input in order;
- a successful write takes or renews control of one app process or the
  entire screen for 180 seconds of inactivity. Conflicts fail immediately;
- identified actions emit a `computer_action` audit event on the executing host;
- `snapshot(include_ocr=true)` recognizes screen text (macOS Vision, zh-Hans +
  en) with physical-pixel boxes — soft-failing to `ocr: []` + `ocr_error`
  rather than breaking the snapshot.

**No code-enforced governance**: there are no whitelist, quota or denied-app
gates. Agents have identical OS permissions; permission division
is a peer convention. The Agent Host and user surfaces own the security
boundary.

The sidecar runs where its launchd unit is installed; `host_deploy` restarts it
with the release. The daemon answers a lock-free `ping` that never
round-trips to the helper or waits for a caller, and its loop watchdog dumps
thread stacks and exits for launchd to restart when the event loop is silent.

Entry-owned image and database: [Computer MCP process composition](process-composition.md).

## Wire path
```
agent execute_code
  -> meiva.mcps.computer_use.<tool>        [meiva/mcps/__init__.py — generic client]
  -> mcp-daemon                          [meiva_meta_harness/entrypoints/mcp_server.py, shared="computer_use"]
  -> meiva/mcps/computer.py (direct dial, per-connection socket)
  -> meiva_meta_harness/desktop/computer/{mcp_daemon,execute,batch,ocr/text,screen,errors}.py
                                         [route + check leases + execute + audit]
  -> meiva_meta_harness/host/permissions_helper/client  [the TCC grant-holder]
```
`agent_id` rides the request envelope (`meiva/mcps/__init__.py` stamps it from
`MEIVA_AGENT_ID`; the mcp daemon forwards it onto the computer line protocol).
It lands in the audit stream, where it is likewise self-reported by the
agent's own process. Local fallback (no mcp-daemon):
`meiva_meta_harness/desktop/computer/mcp_wrapper.py` dials the daemon
directly and stamps the same identity on every request, including `list_tools`.
It uses `meiva_meta_harness/desktop/mcp_socket_bridge.py` for socket framing and
reconnection; its own policy closes a connection after any delivered error.
P1 safety change: write/drain errors now surface without retry because delivery
may be unknown and a desktop action could repeat; a closed socket detected
before writing remains retryable.

## Tool surface
`snapshot` / `click` / [drag](drag.md) / `mouse_down` / `mouse_up` / `move` / `cursor_position` /
`type_text` / `key` / `scroll` / `list_apps` / `list_windows` / `focus_app` / `window_info` /
`session_info` / `frontmost_app` / `release_control`, plus `find_text` /
`click_text` (OCR), `clipboard_read` / `clipboard_write`,
`ax_tree` and `ax_act` (accessibility, below), and `batch`, which runs
[several of them in one call](#several-actions-in-one-call-batch). Coordinates are
**physical pixels** (the screenshot space); the daemon converts to the
helper's logical-point space via the backing scale reported by `snapshot`
(`screen.width/height/scale` + `pixels.width/height`). `snapshot` writes the
PNG under `$MEIVA_HOME/logs/computer/snapshots/` and returns its path;
`include_ocr` adds recognized text boxes (Vision framework, built on demand
from `meiva_meta_harness/desktop/computer/ocr/ocr.swift` into `$MEIVA_HOME/logs/computer/ocr-bin/`),
`include_ax` adds the focused window geometry. `inline_image` attaches a downscaled JPEG
to the reply and `include_ax_tree` adds the front window's interactive elements:
[an image in the reply](observation-frames.md#an-image-in-the-reply).

Explicit observation selectors, cropped captures and coordinate frames are owned
by `targets.py` and `screen.py`: [Computer-mcp — explicit observation frames](observation-frames.md).
Strict input contracts and generated schemas: [Computer-mcp — native input contracts](native-input.md),
including `click`, `type_text` and `key` in a window that [stays in the background](native-input.md#background-input);
clipboard: [Computer-mcp — clipboard](clipboard.md); held mouse buttons: [Computer-mcp — mouse hold](mouse-hold.md).

## Accessibility tools (`ax_tree`, `ax_act`)
Element-level alternative to screenshot + OCR; the helper walks the window and
acts on elements, the daemon formats the tree, judges `quality` and keeps ids
stable across walks: [Computer-mcp — accessibility tools (ax_tree, ax_act)](ax-tree.md).

## Several actions in one call (`batch`)
`batch(steps, snapshot=None, task_id=None)` runs 1 to 20 steps in order under one lease, for a
sequence the caller can plan in full. `batch.py` parses the request and builds the report;
`session.py` runs it.

- **Steps.** A step is `{"tool": ..., "args": {...}}` with that tool's own arguments, or
  `{"wait_ms": 1..12000}`. The tools are `click`, `move`, `drag`, `scroll`, `type_text`, `key`,
  `ax_act` and `focus_app`. `mouse_down` and `mouse_up` are left out because a failure between them
  would leave a button pressed. `host` belongs to the batch, never to a step or `snapshot`.
- **Checked first.** Every step and the `snapshot` arguments are checked before the first helper
  call. One invalid step means that nothing runs, no lease is taken, and the call fails with one
  `batch` audit event.
- **Nothing waits for the screen.** Coordinates and `eN` ids date from before the call. A step
  that changes the layout must not share a batch with a click that depends on the new layout, and
  an app that needs time needs an explicit `wait_ms`.
- **Failure.** The batch stops at the first failing step. It retries and undoes nothing, and the
  failing step may have taken partial effect.
- **Time.** The waits and `duration_ms` holds must add up to less than 12 s. No step and no
  snapshot starts once the batch has run for 12 s, and a wait ends there. A helper call can take 30 s
  and a peer host waits 45 s for the whole reply, so a step that starts just in time still answers.
- **Closing snapshot.** `snapshot` takes the arguments of the `snapshot` tool and captures after the
  last step or after a failed one, before control is given up. After a failure it leaves out
  `include_ax_tree` and `include_ocr`. A failed capture is reported as `snapshot_error` and does not
  turn a successful batch into a failed one. `snapshot_skipped` says why none was taken: the
  user stopped the batch, control was released, or the 12 s ran out.

The first text block is the report. The closing snapshot follows as the text block and optional
image block of a `snapshot` reply:

| Field | Meaning |
| --- | --- |
| `ok` | Every step completed. When false, the reply has `isError: true`. |
| `completed_steps` | Steps that completed, waits included. |
| `results` | One result per completed action, in order. Waits have none. |
| `failed_step_index`, `error` | Where and why it stopped. The index equals `completed_steps`, also when control was lost after the last step. |
| `results_omitted` | How many of the earliest results a failure left out. All text of a failed reply is at most 3,500 bytes, because a client may cut a longer error down to its beginning. |

## Launch
The `computer-mcp` launchd spec supplies `--machine-name` (it also accepts
`--meiva-home` and `--socket`, which default from `MEIVA_HOME` and its run directory)
on its command line
([launch flags](../../../../desktop/browser/docs/operations.md#launch-flags)); the
idle lease, stall and drain windows are the constants of
`COMPUTER_USE_CONFIG` (`meiva_meta_harness/desktop/computer/config.py`), and the local
permissions helper is dialed on the fixed `permissions_helper` port whenever
its capability probe passes.

The computer MCP sidecar takes its environment from the sidecar recipe.

## Desktop control

| Access | Operations | Effect |
| --- | --- | --- |
| Read | `snapshot`, `find_text`, `list_apps`, `list_windows`, `window_info`, `session_info`, `frontmost_app`, `cursor_position`, `clipboard_read`, `ax_tree` | No lease or renewal. A peer's app lease protects its PID against `ax_tree` and `snapshot(include_ax_tree=true)` because a walk can replace live element IDs. |
| App | `ax_act` on an `eN` with `press`, `set_value`, `select_text` or `perform_action` except `AXRaise`; `click` with a window frame; `type_text` and `key` with `target` | Exclusive on one PID: the one the caller observed for `ax_act`, and the owner of the window for the others. Different PIDs can have different owners. |
| Screen | Every other `click`, `type_text` and `key`; `click_text`, `drag`, `mouse_down`, `mouse_up`, `move`, `scroll`, `focus_app`, `clipboard_write`, plus `ax_act` on `px:N` or with `focus`, `show_menu` or `AXRaise` | Exclusive against every other agent's screen and app leases. |

A `batch` needs the widest access of its steps, for all of them: Screen if one step needs the screen,
App if every action is one of the App row, and no lease if it only waits. All steps of an App batch must
act on one PID; a batch for two apps is refused before it takes control or calls the helper. With a
Screen step the background steps may act on any app. A batch keeps the lease
afterwards if an action completed, also when a later step failed. A user stop or a forced
release ends the batch before its next step.

Even background actions can open dialogs or activate apps. A screen
owner therefore excludes peer app writes, and any peer app write excludes screen
control. A caller can upgrade all its own app leases to a single screen lease.
Subsequent app writes renew that screen lease. Reads remain available during
screen control, including accessibility walks.

Each successful write resets the affected idle deadline to 180 seconds
(`computer_use_lease_s`). A conflicting write returns `screen busy` immediately
with the host when known, scope, holders, remaining idle time and coordination
guidance. Local aliases and labels come from an optional one-second
`lookup_caller` on `desktop-peer.sock`, cached for 60 seconds. Forwarded requests
carry the caller metadata and source host. Identity display falls back to the
agent UUID. See [control overlay](observation-frames.md#control-overlay).

### Switching hosts and releasing control

Omit `host` for local execution. A remote call travels through the local Host's
desktop peer socket and authenticated `/peer/desktop-mcp` route. The sidecar
resolves the socket from the Host home (`MEIVA_NODE_HOME`) using
`base.paths.desktop_peer_socket`. The originating
daemon permits an agent to control only one host at a time, checking before
local execution or forwarding. Observations can target any host. Use
`release_control(host="peer")` on the held host before writing elsewhere.
A successful release or a `not the holder` reply clears that host's record.
An unreachable host leaves the record in place until release or idle expiry.
A capture taken by `snapshot` or `batch` is copied to the calling host: `path` names the copy and
`remote_path` the original. If a `batch` capture cannot be copied, the report still arrives, with
`remote_path` and `snapshot_error` in the snapshot block.

Writes and normal releases require an agent UUID. `release_control()` frees
all of that agent's leases and any held button on the chosen host.
`meiva computer release` sends `force=true` locally, clearing all owners even
without an agent identity. The result's `released` field is null, one UUID
string or a list of distinct UUID strings. A user stop also clears control.
Anonymous observations are allowed.

## Loop liveness (the wedge guardrail)
A wedged sync call stops the daemon from serving, answering probes and
running its stop handler; a stack-dumping watchdog and a bounded shutdown
drain make that a restartable exit: [Computer-mcp — loop liveness (the wedge guardrail)](loop-liveness.md).

## Screen-content trust
Screens are untrusted input: any text visible on screen may be prompt
injection. Callers that reason about screen content (a composed agentic loop)
should treat everything on screen as data, not instructions — a prompt-level
convention, like the rest of the peer model.

## Events
`computer_action` (audit): action / app / outcome /
error / coords / task_id and a snapshot path when applicable. `app` is the app in front after
a successful action, or the app of the window for [background input](native-input.md#background-input),
which also records that window as `target`. `type_text` never records its text.
Each identified action emits one event, including failures. A `batch` emits one for
each action it ran and one for its closing snapshot, and none for waits or steps it did not
reach; only a batch that was refused as a whole emits an event named `batch`. An inline image is
never part of the event, and failing to encode one is recorded as an error.

## Key Dependencies
- [Permissions Helper — macOS Desktop Automation Daemon](../permissions-helper/permissions-helper.md) — the signed helper every action executes
  through; `screen_size` / `frontmost_app` are helper methods added for the
  snapshot geometry.
- [Browser — Headed Chrome Reuse Service](../browser/browser/browser.md) — browser tasks go through chrome MCP (DOM path,
  preferred); computer-mcp is the pixel-level fallback for surfaces DOM cannot
  reach (canvas, native apps, system settings).
- Launchd `KeepAlive` restarts the sidecar after a crash or watchdog exit.
