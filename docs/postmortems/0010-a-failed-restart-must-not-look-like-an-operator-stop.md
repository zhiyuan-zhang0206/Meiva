# 0010 — A failed restart must not look like an operator stop

## Summary

A resource-heavy workload pushed a host into memory pressure. The supervisor's
automatic restart of the agent host began, and its up half raised. The failed restart
left the unit's `desired` state non-RUNNING, so the health loop classified the unit as
an operator stop: expected state, no action, no counting, no alert, logged at debug
level. The runner stood down silently until a human forced a restart. The guardrail: a
unit that should be running but is held down is an alertable state, and "expected" is
derived from a recorded operator intent, never from the absence of a desired-state
transition.

## Root cause

Two mechanisms compounded.

**1 — Resource pressure became a network-stack stall.** The runner's egress crossed
two userspace network stacks: the VM manager's and the host proxy's. Under memory
pressure those relays stalled and retries piled up over half-dead connections, while
CPU and the remote services stayed healthy. The symptom "large uploads time out" was a
stalled relay, not link capacity or a remote service.

**2 — A failed self-rescue was reclassified as an operator stop.** An automatic
restart has a down half and an up half. The down half ran; the up half raised. The
failure left `desired` non-RUNNING, and the classifier treated any non-RUNNING
`desired` as intentional:

```python
if runtime.desired is not DesiredState.RUNNING:
    return "held down"
```

That branch exists so a genuine operator stop generates no noise. The system's own
failed rescue was therefore indistinguishable from a deliberate stop. The same failed
restart also retained a native custody record for the half-dead unit, so later starts
were refused until the process group was verified gone.

Why every safety net missed it:

- Tests of the classifier covered the paths it names: explicit stop, retained custody,
  never-restart policy. None required that a restart whose up half fails ends in an
  alertable state.
- The custody record was a lock with no release path for an unclean death. A start
  that found it could only dead-end, which pushed recovery onto a force escalation
  nobody had been told was needed.
- Wake delivery treated its bounded retry budget as terminal. That is acceptable only
  if host recovery is guaranteed within minutes, which is exactly what failed.
- The supervisor had no out-of-band visibility: every "restart held" line lived in
  local logs.
- The workload ran on the same host as the supervisor chain that observes it, with no
  cap or pre-flight budget, so the watchdogs shared its fate.

## Guardrails added

- **Explicit unit intent.** `intent` (running or stopped) with a source replaces
  `desired` as the only policy fact classification reads.
- **A failed restart is a recorded, retryable state.** The failure is recorded with
  its stage (down or up) while intent stays running, and it is deliberately not a
  deferral, so the backoff retry still fires.
- **State-based alert episodes.** A unit that is meant to run but sits in an explicit
  failure state fires one durable alert episode that survives a supervisor restart and
  resolves when the condition clears. The chain has no numeric thresholds.
- **Custody reconciles before it refuses.** A stale custody record whose process group
  is provably gone is released before a cold start refuses. A record that keeps an
  unproven fact still refuses, naming its reconcile steps.
- **Wake re-dispatch waits for a live host.** A missing, stale or unreachable host
  verdict freezes the pending wake, so a host outage cannot burn its dispatch budget.

Unguarded, relying on the rule alone: exhaustion against a reachable host still ends in
a recorded failure rather than an escalation. Load isolation is an operating
convention, not code: drills with sustained network I/O or large working sets run on an
isolated machine, or with hard caps recorded before starting.

## Lessons

- A failed self-repair must become a visible state; a classifier that maps "not as
  desired" to "the operator meant it" turns a rescue failure into silence.
- "Expected" must come from an explicit intent record; deriving it from residual state
  makes the system's own transient failures look deliberate.
- A lock taken by a failed restart needs a release path; a lock whose only exit is
  `--force` turns an incident into a manual-recovery dependency.
- A bounded retry that ends in silence has chosen to drop data; escalation is part of
  the retry design.
- When the watchdogs share fate with the workload, load isolation is observability.

The general rule is condensed in
[`conventions/defensive-patterns.md`](../conventions/defensive-patterns.md).
