# 0011 — A process that cannot be stopped cannot be restarted

## Summary

A computer-use call wedged the daemon's event loop, and the daemon stayed *alive but
unable to serve*: it could not answer health probes, and it could not run its stop
handler, because Python reaches a loop-registered signal handler only through the
loop. Every restart attempt failed at the stop half, the restart breaker held the unit
down, and recovery took a manual kill. The death left no stack, no shutdown line and no
crash report. The wedge had two halves, and the guardrails bound each: a loop-liveness
watchdog that dumps every thread's stack and exits when the loop has been silent past a
configured window, and a shutdown drain bounded by its own deadline, because once the
loop freed, the shutdown that followed *still* never finished.

## Root cause

Two halves, sequential.

**1. The loop was blocked while it was still serving.** Tools execute synchronously on
one event-loop thread (an intentional serialization — the desktop is one machine-wide
resource), so any sync call that never returns wedges the whole daemon. The leading
candidate is the OCR run's own timeout path: `subprocess.run`'s timeout kills the child
and then calls `communicate()` again *without a bound*, and a child in an
uninterruptible kernel wait blocks that second wait. The exact call could not be pinned
afterwards, because no stack was captured, and more than one unbounded candidate
existed.

**2. The shutdown that followed never finished.** When the loop freed, it consumed the
queued SIGTERM and closed the listener, so every new connection was refused. The drain
then cancelled the tracked handlers and awaited `asyncio.gather(...)` and
`server.wait_closed()` with no bound of any kind. It never returned: an idle loop
parked on a wait that never resolves, with its stop signal already consumed, so every
later SIGTERM was a no-op and only SIGKILL could end it.

A drain that cancels handlers and then waits for them can be pinned by any handler that
ignores cancellation or never unwinds. `asyncio.gather`'s `cancel()` only forwards into
its children and leaves the awaiting task parked on a future that never completes
(CPython #32684), so even an external timeout could not have un-parked that await. A
bound there must complete the *wait*, not merely request cancellation.

Why every safety net missed it:

- *Unit tests* drive dispatch on a faked helper. None can see "a supervised process
  that cannot die", and none watched loop liveness or the stop path.
- *The health check* asks "is it answering", and a wedged loop is indistinguishable
  from a dead one at the probe. By design that triggers a restart, which the stop half
  then cannot perform.
- *The stop path* refuses (correctly) to escalate past its window and retains
  ownership; its only exit was an operator's manual kill.
- *Observability*: the unit's log ended before the wedge, with no reason line and no
  stack.

## Guardrails added

- **Loop-liveness watchdog.** A thread that sees no loop beat for the configured window
  writes a reason line, dumps all thread stacks to stderr and exits. The wedge degrades
  to a crash the supervisor restarts on its normal path.
- **Bounded shutdown drain.** On stop, cancel the tracked handlers, then wait with
  `asyncio.wait(..., timeout=...)`, whose own timer completes the wait, and bound
  `server.wait_closed()` with the remaining budget. The budget is deliberately below
  the supervisor's stop window. Past it, dump the stacks and exit.
- **Bounded OCR runs.** Both subprocess runs use a helper whose timeout kills the whole
  process tree and bounds its own post-kill drain.
- **Regression tests** cover the watchdog, the cooperative drain, a handler that
  swallows cancellation, and the bounded OCR runs.

Unguarded, relying on the rule alone: a C-level call that never releases the GIL could
starve the watchdog's own dump. The supervisor still has no force escalation past its
stop window (deliberate); the daemon now must not need it.

## Lessons

- A supervised server must remain able to die. If its stop handler needs the loop, a
  blocked loop is a process nobody can stop — and one nobody can stop is one nobody can
  restart.
- A shutdown drain is a deadline, not a wait. "Cancel the handlers, then await them"
  inherits every handler's unboundedness, and past the listener close the process looks
  dead while it still holds everything.
- A blocked process leaves no record by itself: the guardrail that acts on a wedge must
  also create the evidence at that moment.
- Give synchronous servers a liveness watchdog rather than enumerating block sites:
  bound the sites you can identify, but let the watchdog be the guarantee.
