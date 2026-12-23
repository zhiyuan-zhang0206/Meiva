# 0012 — A stop that removes the message plane needs an outside rescuer

## Summary

A recovery drill stopped the message plane. The gateway would not exit on SIGTERM:
uvicorn's connection-drain phase had no budget, and the gateway's long-lived client
streams never close on their own, so only a force stop ended the process. That force
stop was the last step its executor — an agent turn — completed: the delivery watchdog
then cancelled the turn, and everything after the stop, including the start that ends
the window, had been steps of that turn. Nothing else owned the operation, so the fleet
stayed dark until a human ran `start` from outside the cluster. An out-of-band probe had
detected the outage early and delivered its notice; nothing was left that could act on
it.

The rule: an operation that takes the message plane down cannot be reported, observed
or rescued through it — including by its own executor. Name the rescuer, the record and
the silence bound outside the plane before the first stop leg.

## Root cause

### The trigger: an unbounded connection drain

`uvicorn.run` was called without `timeout_graceful_shutdown`. Its default is `None`:
after SIGTERM, uvicorn closes the listener and then waits, without a bound, for every
open connection to finish. The client channel is a long-lived stream with no reason to
end at shutdown. A second SIGTERM changes nothing — uvicorn treats it as the same
request again, and only a repeated SIGINT escalates to a forced exit — so SIGKILL was
the only exit left.

### Why the outage outlived its trigger

The stop's failure was survivable; the force stop worked. What turned it into an outage
is that the rest of the operation belonged to a turn, and that turn was cancelled
*correctly*: it had been inside one tool call for too long, and ending that is what the
watchdog's stall sweep is for. Two independently reasonable decisions composed into a
permanent stop — the stop's deadline (fail the stop, keep the hold, report) and the
watchdog's (cancel a turn that is not progressing). Neither knew what the other held.

At the time an explicit hold also kept a stopped home from being restarted under an
operator who was still working. Its release path was that operator, so a stop whose
operator ceased to exist had no exit. Nothing recorded that this home was *supposed* to
be serving again by a declared time, which is why a maintenance window and an outage
were indistinguishable from outside.

### Why every safety net missed it

- *Tests.* The launch parameters were assembled inside `main()`, where no test could
  reach them, and no test started a real server with a live stream and a SIGTERM.
- *The stop's deadline* did its job: it reported the failure and exited non-zero. A
  deadline with no escalation path hands the last step to a human, and it assumed the
  human was there.
- *The delivery watchdog* judged one turn, correctly. It had no notion of what that turn
  owed the world.
- *The drill's design* put the control room and the operation's record inside the fleet
  being stopped, so its observers shared fate with its target.
- *Monitoring* worked and was not enough. In-band observers died with the plane. The
  out-of-band probe on another machine detected the outage and announced it, but an
  alert that ends at a notice channel is a message, not a response. What was missing was
  a named actor outside the blast radius, holding the staged commands and pre-authorized
  to use the force tier.

## Guardrails added

- **A bounded drain.** The server gets a graceful-shutdown budget; past it uvicorn
  cancels the remaining request and stream tasks and runs lifespan shutdown. The
  supervisor's stop ceiling is derived from the same setting, so a server still draining
  is never reported as a failed stop. A test launches the production server class in a
  child process, holds a live stream open, sends SIGTERM and asserts a bounded exit;
  removing the setting turns it red.
- **Streams end themselves.** A long-lived stream polls for shutdown between frames and
  ends, so clients reconnect at once instead of spending the budget.
- **The hold was deleted.** A stop leaves no non-expiring state behind. That removed
  *this* failure; it did not guard the class.
- **A stop settles turns, in-band.** Running turns are recorded for resumption before
  the host exits. That guards a live home, and cannot rescue a stop-class window: the
  agent that would resume has no host left to run on.
- **The stop-class drill rule**
  ([graceful maintenance](../conventions/operations/graceful-maintenance.md)). Keep the
  operation's progress record and its recovery access off the stopped plane, and record
  the operation, its phase, its scope and the actor responsible for recovery *before*
  the stop.

Unguarded, relying on the rule alone: nothing in the system knows a home was supposed to
be serving by a declared time, so no detector can tell a window that ran long from a
maintenance stop. A stop-class window run the same way — an agent turn issuing the stop,
the plan living in that turn — reproduces this class with a different trigger.

## Lessons

- An operation that removes the message plane must be rescued from outside it. The only
  three things that can survive are a named actor on another machine, a record on
  another machine, and a staged command the actor is already authorized to run.
- "The stop exited 0" is one leg of a window, not the window. A window has an intent —
  down until something, then up — and if that intent is written nowhere, its end is a
  human obligation that nobody has been told they hold.
- A correctly cancelled turn can still be an outage. Pair the cancellation with what the
  turn still owed.
- A hold that cannot expire must name its rescuer.
- Detection without a responder is a message, not a response. Count the actors, not the
  alerts.

The drain half is the general rule
["A shutdown drain is a deadline, not a wait"](../conventions/defensive-patterns.md#a-shutdown-drain-is-a-deadline-not-a-wait).
The rescue rule is
[there too](../conventions/defensive-patterns.md#a-stop-that-removes-the-message-plane-needs-an-outside-rescuer).
