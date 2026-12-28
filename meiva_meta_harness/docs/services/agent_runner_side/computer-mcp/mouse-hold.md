# Mouse hold (`mouse_down` / `mouse_up`)

`drag` presses and releases inside one call. `mouse_down` / `mouse_up` split that
across calls, for a slider with pauses, press-and-hold or a path of several moves; the
caller composes waits and loops in execute_code. That is state that outlives a call,
so the helper owns it and every way it ends is covered.
The client calls are in `meiva_meta_harness/host/permissions_helper/client_stateful.py`, with the clipboard's.

## Contract
- `mouse_down(x, y, button="left", modifiers=[], frame=None)`: `x`/`y` both or neither
  (neither presses at the pointer; a frame needs them). `modifiers` come down first and
  stay down. `mouse_up(x, y, button="left", frame=None)` takes no modifiers: they belong
  to the press. Strict input: unknown field, bad button or modifier, half a position all
  fail before any event. Both are Accessibility-gated, stoppable by the corner fail-safe
  ([Computer-mcp — native input contracts](native-input.md)) and need `ping.mouse_hold_v1`, otherwise the client
  refuses. `mouse_down` requests the capture badge for the window it lands on
  ([Computer-mcp — explicit observation frames](observation-frames.md)); `mouse_up` does not.
- One button at a time (`HeldMouse` in `helper/Input.swift`, guarded by one lock). A
  second `mouse_down`, or a `mouse_up` of a button that is not held, is an error with no
  event posted; the latter names the button actually held, or why the helper released it.
  While held: `move` and `scroll` post that button's dragged events (left, right or
  other kind, so the target app sees a drag) carrying the held modifiers; `click` and
  `drag` are refused; `key` and `type` still work.
- `mouse_up(x, y)` drags to the point first, then releases there; without a position it
  releases at the live pointer (the last point Meiva put it at if unreadable). The press's
  release and modifier events are allocated at the press, so a release never fails for
  want of an event.

## Ways a hold ends
1. `mouse_up`. The button comes up, then the modifiers in reverse order.
2. The stop gesture. Any fail-safe refusal in `dispatch` releases at the parked pointer;
   a monitor timer (100 ms, alive only while a button is held) notices a parked pointer
   with no call at all, stops the badge and releases. An unreadable pointer never ends a
   hold by itself.
3. Idle bound: 30 s (`heldIdleTimeoutSeconds`) with no `mouse_down`, `move` or `scroll`;
   released at the live pointer, one stderr line.
4. When a button is held, the daemon calls `mouse_release_all` on release by
   its owner (even after expiry), a forced release, a user stop, or before a
   different agent takes control. Observations leave the button alone.
   A failed cleanup keeps the recorded owner for a later retry. A release
   reports `mouse_release_error` and records the error in the audit event.
   With no further input the helper's independent idle bound still applies.
   Daemon shutdown makes no blocking helper call.

Cases 2 and 3 leave a notice. The next mouse reply (`click`, `drag`, `move`, `scroll`,
`mouse_down`, `mouse_up`) carries `auto_released: [{button, reason, x, y, held_seconds,
message}]` once; a `mouse_up` refused for that reason says so in its error.

## Audit and limits
`computer_action` coords are `x,y,button` (`pointer,button` without a position). A helper
that dies while a button is down cannot release it; a physical click clears it. Whether
real apps treat the synthetic drag and the release as a hand would is not established by
the harnesses, which use inert event substitutes: it needs a real desktop.
