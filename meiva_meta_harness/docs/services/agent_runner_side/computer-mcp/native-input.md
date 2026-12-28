# Native input contracts

`meiva_meta_harness/desktop/computer/input.py` owns strict action inputs and derives the
MCP schemas. Invalid booleans, strings, nonfinite coordinates, unknown modifiers,
unknown buttons, duplicate modifiers and out-of-range values fail before input
is posted. Negative global coordinates remain valid for multiple displays.
`meiva_meta_harness/host/permissions_helper/wire.py` owns Python result shapes; `client.py` retains its
existing explicit type exports for consumers.

`click(x, y, button="left", click_count=1, modifiers=[], duration_ms=0)` accepts
left/right/middle buttons and one to three clicks. The legacy `double=true`
means two clicks; supplying a conflicting click_count fails. Each press may be
held for 0..5000 ms, with a 75 ms gap between clicks. Modifier names are
`shift`, `ctrl`, `alt` and `cmd`, held through the whole sequence.

`key(key=... | keycode=..., modifiers=[], duration_ms=0, cmd=false)` accepts
exactly one supported name or an integer macOS virtual keycode in 0..65535.
Modifier key names themselves are supported. A key may be held atomically for
0..10000 ms. The legacy cmd flag is combined with the explicit modifiers.
The helper preallocates every event before pressing, then releases the key and
modifiers with local defer blocks. Click also releases every mouse press before
returning. These bounded actions fit the existing helper RPC timeout.

`type_text(text)` types a string into the focused field. A `text` that is not a string is refused,
and no validation error repeats it.

`move(x, y, modifiers=[])` moves the pointer without clicking. `cursor_position()`
reads the actual native cursor and returns physical x/y using the daemon's
current measured scale, rather than the last synthetic click. `scroll(dx=0,
dy=0, modifiers=[], x=..., y=...)` requires dx or dy, each a signed Int32 pixel
delta. Explicit positions require both x and y; otherwise scroll reads the live
native cursor in logical points and does not divide it again.

Positions use the existing screenshot pixel coordinate system by default.
Click, move, scroll with explicit coordinates and both drag endpoints accept an
explicit region snapshot `frame`, converting local pixels with its origin and
scale. They do not replace whole-screen scale or tracked pointer state. A window
frame never maps to the screen: `click` uses it for [background input](#background-input), and
every other pointer tool refuses it.

The clipboard tools are in [Computer-mcp — clipboard](clipboard.md).

## Background input

Three calls act on one window while it stays in the background. The window is always explicit, and
without one the same tool is foreground input.

| Call | Helper method | Accepted |
| --- | --- | --- |
| `click(x, y, frame=...)` with the `frame` or `inline_frame` of `snapshot(target=...)` | `bg_click` | One left click, without modifiers, `double` or `duration_ms` |
| `type_text(text, target={pid, window_id})` | `bg_type` | 1 to 2048 Unicode code points. The only control characters are line breaks and tabs, which press Return and Tab. |
| `key(key=... or keycode=..., target={pid, window_id})` | `bg_key` | `shift` and `alt` as modifiers, no `cmd`, `ctrl`, modifier key (keycodes 54 to 63) or `duration_ms` |

What the helper does with them, its replies and the reasons for which it refuses are in
[Permissions helper — background input](../permissions-helper/permissions-helper.md#background-input).
The daemon adds this:

- **No fallback.** A background call is sent to its background method or fails. It is never repeated
  as foreground input, also not on a helper without `ping.bg_input_v1`, which is an error that asks
  for an update. The caller decides whether to use `ax_act`, or `focus_app` and an ordinary call.
- **Refused before the helper is asked.** Input outside the table fails with
  `background_refused/unsupported_input: <hint>` before any lease or helper call. A longer text is not
  split, because the focus could move between two parts. An explicit `target: null` is an error, so a
  script whose window lookup found nothing does not type into the app in front.
- **Two kinds of error.** `background_refused/<reason>` in an error means that nothing was pressed or
  sent, so another way is safe to try. After any other error a part may have been done, so look at the
  window first.
- **Coordinates.** `CaptureFrame.window_point` divides the image pixels by the scale of the frame. It
  also sends the size the window had in the capture, so the helper refuses a window that was resized
  since. The tolerance is one point plus one pixel of the frame, because a downscaled image rounds its
  short side down. A window that only moved is still clicked at the right place.
- **Replies** are passed on whole. `unanswered: true` means that the press may have run, and `posted`
  counts key presses without a receipt: capture the window again to see the effect.
- **Control** covers the app of the window, not the screen: [desktop control](computer-mcp.md#desktop-control).

Extended options on existing methods require ping.native_input_v1 from the
helper. An older running helper fails explicitly before a right button or
modifier request can be silently ignored. New method names already fail when
unknown. Background input requires ping.bg_input_v1 in the same way.

## Corner fail-safe (user stop gesture)

To stop Meiva, the user moves the mouse to the top-left corner of the main display and
keep it there until Meiva stops. This is a best-effort sampled check in the helper
(`cornerFailsafe` in `helper/Input.swift`), not a keyboard listener, cancellation
token or resident poller; it runs only while a desktop action is executing, or
while Meiva holds a mouse button across calls.

- Trigger: the live pointer (`CGEvent(source: nil).location`, CG global
  coordinates, origin top-left) within 1 point of the origin of
  `CGDisplayBounds(CGMainDisplayID())`. It is the real corner, not
  `x <= 0 && y <= 0`, which a display up-left of the main one would turn into a
  whole quadrant. Only the main display's corner counts; there is no hot-zone
  size or dwell time. The pointer is not attributed, so an agent move onto the
  corner also trips it.
- Checked: before `click`, `drag`, `move`, `focus_app`, `type`, `key`, `scroll`,
  `clipboard_write`, `mouse_down`, `mouse_up`, `ax_act`, `bg_click`, `bg_type` and `bg_key` (in `dispatch`, after the Accessibility grant gate); inside
  `drag` before each of its 12 movements; and in 20 ms slices of every click or
  key hold and of the gap between clicks. Not checked: observation (`snapshot`,
  `cursor_position`, `screen_size`, `ax_tree`, `ax_window_info`, `list_*`,
  `window_info`, `frontmost_app`, `session_info`, `clipboard_read`, `ping`), so the model can still
  look at the screen while the pointer is parked.
- Cleanup bypasses the check. A stopped action still posts the mouse-up,
  key-up and modifier releases it pressed (modifiers last, in reverse order of
  pressing), and nothing else. A stopped drag or
  long press releases the button where the pointer is parked, not at the planned
  drag end or click point (that would drop the item or complete the click, and
  move the user's pointer). If the pointer cannot be read mid-drag, the release
  is at the last point sent.
- Result: the helper reply is `{"ok": false, "error": ..., "error_code":
  "user_abort"}`; `client.parse_reply` raises `UserAbortError` (a
  `PermissionsHelperError`), and the daemon returns it as an ordinary failed
  tool call (`UserAbortError: Stopped by the user ...`) audited with outcome
  `error`. Nothing retries it or falls back, and nothing is replayed after the
  mouse moves away: the next request is checked against the pointer at that
  time. While the pointer stays in the corner every later desktop-changing call
  fails the same way. An unreadable pointer is a different, plain error. A button
  held across calls is released by the stop too: [Computer-mcp — mouse hold](mouse-hold.md).
- Limits: events already handed to the system, an AX action already in flight
  and a quick swipe through the corner between samples cannot be recalled or
  seen; a drag competes with the human hand, so the pointer must be held there
  for a moment. The helper advertises `ping.corner_failsafe_v1`; a helper built
  before it has no fail-safe, and Python does not refuse its actions.

The only cross-call held input is one mouse button ([Computer-mcp — mouse hold](mouse-hold.md)); nothing
is held in a background window. A caller composes repeats and waits through
execute_code. A user screen release changes lease ownership and lets go of a
held button; it does not interrupt a synchronous native press.
Global Escape cancellation remains
unsupported. Native source harnesses exercise inert event substitutes; a
successful compile or socket test does not establish real desktop delivery.
