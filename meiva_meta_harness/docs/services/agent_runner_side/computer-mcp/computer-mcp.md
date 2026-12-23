# Computer-mcp — computer-use executor

## What it is
The executor layer of the computer-use capability. One
per-machine daemon (the `meiva_meta_harness/desktop/computer` module family: `mcp_daemon.py`,
`execute.py`, `ocr_text.py`, `screen.py`, and `errors.py`; installed as the
`computer-mcp` launchd sidecar) sits between agents and the desktop:

- every action executes through the signed permissions helper
  (`meiva_meta_harness.desktop.permissions_helper`), the only process holding the macOS TCC
  screen-recording / accessibility grants — no new code path touches
  CGEvent / screencapture directly;
- actions are serialized machine-wide (one asyncio lock around execute), the
  same serial choice browser-mcp made for the browser — the desktop is one
  shared screen;
- every action is audited as a `computer_action` event (outcome ok / error)
  — facts for later review, nothing is refused here;
- screen ownership is coordinated (Phase 2): one holder at a time with a
  renewable lease (600s), FIFO queue for peers (30s wait),
  explicit `release_control`, and a user kick via `meiva computer release`;
  resource coordination, not governance (who may act is a peer convention);
- `snapshot(include_ocr=true)` recognizes screen text (macOS Vision, zh-Hans +
  en) with physical-pixel boxes — soft-failing to `ocr: []` + `ocr_error`
  rather than breaking the snapshot.

**No code-enforced governance**: there are no whitelist, quota or denied-app
gates. Agents have identical OS permissions; permission division
is a peer convention. The Agent Host and user surfaces own the security
boundary.

The sidecar runs where its launchd unit is installed; `host_deploy` restarts it
with the release. The daemon answers a lock-free `ping` that never
round-trips to the helper or takes the action lock, and its loop watchdog dumps
thread stacks and exits for launchd to restart when the event loop is silent.

Entry-owned image and database: [Computer MCP process composition](process-composition.md).

## Wire path
```
agent execute_code
  -> meiva.mcps.computer_use.<tool>        [meiva/mcps/__init__.py — generic client]
  -> mcp-daemon                          [meiva_meta_harness/entrypoints/mcp_server.py, shared="computer_use"]
  -> meiva/mcps/computer.py (direct dial, per-connection socket)
  -> meiva_meta_harness/desktop/computer/{mcp_daemon,execute,ocr_text,screen,errors}.py
                                         [serialize + audit + execute]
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
`ax_tree` and `ax_act` (accessibility, below). Coordinates are
**physical pixels** (the screenshot space); the daemon converts to the
helper's logical-point space via the backing scale reported by `snapshot`
(`screen.width/height/scale` + `pixels.width/height`). `snapshot` writes the
PNG under `$MEIVA_HOME/logs/computer/snapshots/` and returns its path;
`include_ocr` adds recognized text boxes (Vision framework, built on demand
from `meiva_meta_harness/desktop/computer/ocr/ocr.swift` into `$MEIVA_HOME/logs/computer/ocr-bin/`),
`include_ax` adds the focused window geometry.

Explicit observation selectors, cropped captures and coordinate frames are owned
by `targets.py` and `screen.py`: [Computer-mcp — explicit observation frames](observation-frames.md).
Strict input contracts and generated schemas: [Computer-mcp — native input contracts](native-input.md);
clipboard: [Computer-mcp — clipboard](clipboard.md); held mouse buttons: [Computer-mcp — mouse hold](mouse-hold.md).

## Accessibility tools (`ax_tree`, `ax_act`)
Element-level alternative to screenshot + OCR; the helper walks the window and
acts on elements, the daemon formats the tree, judges `quality` and keeps ids
stable across walks: [Computer-mcp — accessibility tools (ax_tree, ax_act)](ax-tree.md).

## Launch
The `computer-mcp` launchd spec supplies `--machine-name` (it also accepts
`--meiva-home` and `--socket`, which default from `MEIVA_HOME` and its run directory)
on its command line
([launch flags](../../../../desktop/browser/docs/operations.md#launch-flags)); the
lease, queue, idle, stall and drain windows below are the constants of
`COMPUTER_USE_CONFIG` (`meiva_meta_harness/desktop/computer/config.py`), and the local
permissions helper is dialed on the fixed `permissions_helper` port whenever
its capability probe passes.

The computer MCP sidecar takes its environment from the sidecar recipe.

## Screen ownership (Phase 2)
The desktop is one shared screen; multi-step flows must not interleave. The
first action on an idle screen implicitly acquires ownership; every action
renews the holder's lease (`computer_use_lease_s`, 600s); a holder that
stops acting loses ownership when the lease expires. While someone else
holds the screen, a request queues FIFO up to `computer_use_queue_timeout_s`
(30s) and then fails with a readable `screen busy` error — retry after
`release_control` or the lease expiry. `priority="high"` (any tool arg) jumps
the queue — FIFO among highs — so a P0 task is not blocked behind a normal
task's whole session. `release_control` hands the screen to
the next waiter; `meiva computer release` (CLI) force-kicks any holder (user
last resort, logged but not audited — no agent identity). The action lock
still serializes individual executions underneath; ownership decides WHO may
act, the lock decides WHEN.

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
error / coords / task_id and a snapshot path when applicable.
Each identified action emits one event, including failures.

## Key Dependencies
- [Permissions Helper — macOS Desktop Automation Daemon](../permissions-helper/permissions-helper.md) — the signed helper every action executes
  through; `screen_size` / `frontmost_app` are helper methods added for the
  snapshot geometry.
- [Browser — Headed Chrome Reuse Service](../browser/browser/browser.md) — browser tasks go through chrome MCP (DOM path,
  preferred); computer-mcp is the pixel-level fallback for surfaces DOM cannot
  reach (canvas, native apps, system settings).
- Launchd `KeepAlive` restarts the sidecar after a crash or watchdog exit.
