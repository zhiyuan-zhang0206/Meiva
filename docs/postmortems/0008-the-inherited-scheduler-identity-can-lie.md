# 0008 — The inherited scheduler identity can lie

## Summary

A health probe's automatic rollback started services beneath its own launchd job,
registration booted that job out, and the recovery tree died mid-flight, leaving the
host paused with its deploy lease orphaned. This is the
[0005](0005-a-supervisor-cannot-replace-itself.md) class a second time, but the guard
added then never fired: it keyed on the inherited `XPC_SERVICE_NAME`, and on current
macOS that variable only reaches the job's DIRECT child. Every exec'd descendant
reads `"0"`, which is exactly where converges run. Registration now proves ownership
against the scheduler's own view: the job's live pid inside this process's ancestry.

## Root cause

The 0005 fix was built on "launchd injects the label into the job and its
descendants". On macOS 26 that is false in the descendant direction: a disposable
LaunchAgent shows that the direct job process reads its label, while every exec'd
child reads `"0"`. The rollback's grandchild therefore read `"0"` — not `None`, not
the label — fell straight through the guard, and booted out the job. launchd sent
SIGTERM to the tree, so the rollback's `finally` block never resumed the host or
released the lease. The lease was later reclaimed, but the pause had no owner left.

Why every safety net missed it:

- The 0005 regression tests model launchd at the subprocess boundary by setting the
  environment variable. They pinned the guard's LOGIC while sharing its wrong
  premise; the OS contract itself was never validated against a live agent.
- The damage happens in an auto-rollback under a launchd job, the least reproducible
  environment there is; nothing exercised the guard there.
- The visible symptom was ports still held by the old processes. The actual killer
  surfaced only in the unified log, where launchd's `bootout initiated by:` lines
  name the whole process chain.

## Guardrails added

- An ancestry check asks `launchctl print` for the job's live pid and walks this
  process's ancestry. Proven ownership defers; everything else proceeds as before.
  The environment match remains only as the direct child's fast path, never as the
  proof for descendants.
- Tests cover "env reads `"0"`, ancestry proves self → defer", the external reload
  that must still proceed, and the walk's unproven cases (not loaded, not running,
  unreadable ancestor). Restoring the env-only guard turns the defer tests red.
- The mechanism was validated with a disposable LaunchAgent on a real host before
  shipping, so it is observed, not assumed.

No CI runs a real launchd lifecycle; the live-host experiment remains the evidence for
the OS contract.

## Lessons

- An inherited environment variable is a hint, not an identity. Verify process
  ownership against the scheduler's own view of the live process.
- A guard keyed on an unvalidated platform contract is a guard in name only. When CI
  cannot exercise the contract, reproduce the mechanism on a real host with a
  disposable experiment before trusting the fix.
- A source comment must not promise more than the code knows.
