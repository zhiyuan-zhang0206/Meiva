# Explicit observation frames

`meiva_meta_harness/desktop/computer/targets.py` owns stateless observation selectors
and coordinate validation. A `WindowTarget` pairs `pid` with `window_id`;
native operations must resolve both against the live window server rather
than substituting the frontmost app. An app selector is an exact display name
or bundle identifier; an explicitly empty or malformed selector is an error.
An `AppTarget` selects exactly one `pid` or `bundle_id` for explicit AX
observation or foreground activation. Native activation must reject missing or ambiguous apps
and confirm the requested process became frontmost. It does not select a
particular window; callers must capture a fresh observation after activation.

`CaptureFrame` describes screenshot-local pixels with `coordinate_space`,
`origin` in global logical points, `scale`, and physical `pixels.width/height`.
`window_pixels` additionally requires a `target` containing the owning `pid`
and `window_id`; `region_pixels` has no window identity. Callers can return
this frame intact with pointer coordinates. The region mapping adds the
logical origin after dividing the local pixels by the measured scale. The window
mapping gives a point of that window instead, wherever the window is now. Both
reject points outside the image. A window frame supports one operation, a single
left `click` that leaves the window
[in the background](native-input.md#background-input); every other pointer tool
refuses it, because the window may be covered or off the screen. Neither frame
selects an app persistently or implicitly focuses it.

`screen.capture_region` accepts an integer logical rectangle (`x/y/w/h`) wholly
within the current main display. It preserves negative global origins and
measures backing scale from the PNG, rejecting inconsistent dimensions.
Partial clipping, regions on another display and mixed-display rectangles
are outside this capture contract. A local capture must not replace or seed
the daemon's whole-screen scale or whole-screen OCR cache; cold-start
`current_scale` fallback in `computer-mcp` reconciles `screen_size` reports
against the active CoreGraphics display mode.

Observations can run across hosts while another agent controls the screen.
Each host keeps whole-screen OCR results separately for up to 64 recent
callers. `find_text(snapshot_fresh=false)` can reuse only the caller's own
results, including an empty result. Concurrent calls share the first OCR
helper build and run recognition independently. Reads leave the control
deadline unchanged. Activating an app with
`focus_app` takes [screen control](computer-mcp.md#desktop-control).

## Public operations

`snapshot(region={x,y,w,h})` returns `source="region"` and a frame. Its OCR boxes
are local to that capture and do not replace the whole-screen OCR cache.
`snapshot(target={pid,window_id})` returns `source="window"` and a window frame.
Selectors are mutually exclusive. Whole-screen calls retain the existing
screen/pixels result and include_ax behavior; include_ax is refused for local
captures because it would combine different coordinate spaces.

Zoom is a region capture, not a separate tool: `region` crops at the display's
native pixels (a Retina point is two pixels) and the returned frame maps crop pixels
back to the screen. The PNG at `path` is never resized: it reaches the model through
`meiva.self.attach` as the file's own bytes, and the only repository limits are skips
(image over the provider's pixel or byte cap, `meiva_harness/lm/attach/packing.py`), never
shrinking. The provider may still downscale it, so a small crop is read at full
detail while a whole-screen capture may not be. Upscaling a crop would add no pixels
the display did not have, so there is no `upscale` option.

`list_apps()` lists running processes with nullable display name and bundle ID.
`list_windows(app=...)` returns layer-zero, nonempty windows, including small
dialogs and off-screen windows. It requires Screen Recording for metadata and
rejects missing or ambiguous explicit app selectors. `focus_app(target={pid})`
or `focus_app(target={bundle_id})` explicitly activates one running app and
confirms the focused PID through AX. A failed postcondition may follow an
activation side effect; callers must capture again before deciding their next
action. The helper pumps bounded default-run-loop turns for AppKit freshness.

Window captures use macOS 14+ ScreenCaptureKit's desktopIndependentWindow filter,
exclude cursor/shadow pixels, and recheck PID/window ID and geometry after the
capture. Bounded callbacks pump the main run loop instead of blocking it on a
semaphore. Closed, recycled or moving targets fail explicitly. No title or
geometry matching selects an AX window. A caller can explicitly raise a real
AX window root through ax_act perform_action/native_action="AXRaise" only when
that element reports the action, then activate its app and capture again.
[Background input](native-input.md#background-input) needs neither step: it names
its window by the same `pid` and `window_id` as the capture.

## An image in the reply

`snapshot(inline_image=true)` attaches a JPEG of the capture as an MCP image block after
the JSON text block, and adds `inline_frame` to that JSON (`inline_image.py`). It works for
whole-screen, `region` and `target` captures. The PNG, `path`, `pixels` and any `frame` are
the same as without it.

- `inline_frame` is a `CaptureFrame` in the JPEG's pixels. Pass it unchanged as `frame` with
  coordinates read from the attached image. Without `frame`, coordinates mean full-resolution
  screen pixels. A whole-screen capture gets a `region_pixels` frame at origin 0,0. A window
  capture keeps `window_pixels` and its target, which only `click` accepts.
- A whole-screen reply still has no top-level `frame`. Its absence is how the daemon
  recognizes a capture that may set the whole-screen scale and OCR cache.
- The size is the largest one within `max_edge` (256 to 2576, default 1568) that Claude reads
  without resizing: at most 1568 patches of 28x28 px up to an edge of 1568, and at most 4784
  above it, which only models with high-resolution vision read as is. A capture is never enlarged.
- One scale holds for both axes. The short side rounds down, and the strip that no longer
  fits, less than one JPEG pixel, is cropped instead of squeezed in.
- The JPEG is at most 3 MiB. A capture that cannot be encoded fails the call.
- `include_ocr` and `include_ax` report full-resolution pixels and are refused with
  `inline_image`.

`snapshot(include_ax_tree=true)` adds the `ax_tree(mode="interactive")` result for the frontmost
app as `ax_tree`, for whole-screen captures only. The daemon pins that app's PID before the
capture and applies the [peer app lease check](computer-mcp.md#desktop-control). Its
coordinates are in `inline_frame` when an image is attached, and otherwise in full-resolution
pixels. A front window on another display is outside the main-display capture, so pointer tools
refuse its coordinates with `inline_frame`; `ax_act` on its `eN` ids still works. A failed walk
fails the call, while a poor tree is returned with `quality.ok=false`.

## Control overlay

The signed helper's `control_overlay_v1` displays a dashed orange
(`#ED8755`) border and an owner label. Each successful write refreshes
`overlay_show` and the helper watchdog. A `batch` that needs a lease also shows
it before its first step, because it can run for 12 seconds. If no action
completes, the overlay returns to the leases that remain, or is hidden.
Screen control shows one owner.
App control lists owners with their apps and uses the longest remaining
lease for the watchdog. Earlier expiries update the list. Remote owners
include their source host. ScreenCaptureKit excludes the overlay window
from screen captures so the border and label stay out of OCR.

Releasing the last lease or stopping control hides the overlay with
`overlay_hide` and stops the capture badge. An unavailable overlay logs
a warning and leaves the desktop action's result intact.

## Capture badge on the operated window

While an agent operates a window, macOS can show its own "this window is being
captured" badge on it. The system draws it only for a live ScreenCaptureKit
stream, not for a single screenshot, so the permissions helper keeps a minimal
stream on the window an input lands on. The helper
decides the window from facts it can read at the moment of the input, and shows
nothing when it cannot establish one.

- Window decision (`indicatorWindow` in `helper/Indicator.swift`), from
  `CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements])`
  in its front-to-back order, in the same global coordinates as input:
  - `click`, `move`, `scroll`: the first window whose bounds contain the point;
    `drag`: the same for its start point; `mouse_down`: its position, or the pointer's when it names none (a half-given position marks nothing; `mouse_up` marks nothing). If that topmost window is not layer 0
    (a menu, popup or system UI), the click lands on it, so nothing is marked and
    the ordinary window behind it is not.
  - `type`, `key`: the frontmost application's PID (after `refreshAppKit`, so the
    answer is not a stale cache) and that PID's frontmost layer-0 on-screen window.
  - `ax_act`: inside `axAct`, after its stale checks and before the action, the
    element's window frame (position and size of the walk's window element) is
    matched, to 1 point, against the layer-0 windows of the already pinned PID;
    exactly one match marks it, otherwise nothing.
  - `focus_app` produces no input and marks nothing. No private API is used.
- Timing: `dispatch` decides and requests the badge after the corner fail-safe and
  before the input is posted, so a stopped action marks nothing. Requesting never
  waits: the lease is recorded under a lock and the ScreenCaptureKit window query
  and `startCapture` run on a private serial queue through their completion
  handlers. The badge cannot delay or fail an input; a failure (no Screen
  Recording grant, window gone) is one stderr line.
- Lease: one 64x64, 1 fps, no-cursor `desktopIndependentWindow` stream at most,
  frames dropped on a private queue, held for 10 s per input. The same window only
  extends the expiry, never shortens it; another window stops the old stream
  first. The helper ends the lease on a private-queue timer, so a daemon that dies
  leaves the badge for at most 10 s. Each lease has a generation: a window query or
  start that finishes after its lease was replaced, stopped or expired is discarded
  and its stream stopped at once. A stream the system ends clears the lease.
- Stop: the corner fail-safe stops the stream before it reports the refusal. The
  daemon calls `indicator_stop` (served only with `ping.capture_indicator_v1`) when
  the last holder releases control. It is a no-op without a stream. The client
  refuses it on a helper without the capability, and the daemon logs a warning.
  There is no wire method that asks the helper to show a badge.
- Failure semantics, an explicit exception to fail-fast because the badge is
  display-only: a failure to show or to stop it is logged and never fails or
  changes the outcome of an action or a release.
- Harnesses exercise the window decisions and the lease with inert system
  substitutes. Whether macOS actually draws the badge, and that ScreenCaptureKit
  completions arrive while the helper's accept loop is blocked, need a real
  Screen Recording grant and are checked by hand.
