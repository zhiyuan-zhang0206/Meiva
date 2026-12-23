# 0001 — A rollout cannot deliver its own protection

## Summary

A deploy was planned as though a safeguard shipping *in that deploy* were already
protecting it. The first deployment of any safety mechanism is, by construction,
unprotected by that mechanism. The orchestration process of a rollout is *always
the old code*, because a running Python interpreter does not adopt a tree checked
out underneath it: new orchestration behavior takes effect one rollout later than
it lands. The mechanical guardrail is a design pattern rather than a check: a leg
that needs a new fact reads it itself instead of waiting to be told by its parent.

## What broke

The class showed up in three forms:

- Hosts finished a rollout with the new checkout but processes still running the
  old commit. The plan expected a controller to notice and restart them. That
  controller shipped in the same rollout, so the running watchdogs did not have it.
- A manual step relied on a hold that keeps the deploy lease alive. The hold also
  shipped in that rollout, so the lease had already been released.
- An old orchestrator spawned a new child without a flag that the rollout itself
  introduced. The child gated by default, the parent read its non-zero exit as a
  failed start, and it reverted a target that was already serving.

## Root cause

A rollout executes under the process that started it. The updater begins, imports
its orchestration modules, and only afterwards moves the tree. From that moment the
on-disk code and the executing code are different programs, and every decision the
rollout makes — what to spawn, what flags to pass, when to give up, whether to roll
back — is made by the older of the two. The same holds for every daemon that was
already running when the checkout moved.

So a change to deploy safety is inert for exactly one rollout: its own.

Why every safety net missed it:

- **Tests.** The suite exercises the orchestration as a single version. No fixture
  has one commit's orchestrator drive another commit's tree, which is the only
  configuration where this bug can be expressed.
- **Review.** The diff adding a controller reads as correct, because it is. The
  defect is in the belief about when the change becomes live, and that belief lives
  in the deploy plan, not in the code.
- **The plan itself.** The brief asserted the new safeguard as available. A brief is
  prose; nothing type-checks it.
- **The status surfaces.** The checkout version and the running version are shown
  separately because a checkout can move without a restart. Reading them correctly
  still requires knowing that the healer for that state had not shipped yet.

## Guardrails added

- **Read the fact, do not wait to be handed it.** Instead of depending on a flag the
  old parent would have to know to pass, the new child observes the live update
  lease itself and waives its readiness verdict. The same fact is reached entirely
  inside the new code.
- **The rule, written down** in
  [`conventions/defensive-patterns.md`](../conventions/defensive-patterns.md).

**Still unguarded, deliberately.** Nothing mechanically detects "this plan assumes a
safeguard that ships in this rollout". The human check is cheap:
`git cat-file -e <old-sha>:<path>` before relying on any mechanism during its own
deploy.

## Lessons

- **The first deployment of any safety mechanism is unprotected by it.** Plan the
  manual and verification steps of such a rollout as if the old code were running,
  because it is.
- **A running process does not adopt a tree checked out underneath it.** Any
  long-lived process — daemon, watchdog, orchestrator, agent — keeps executing the
  code it imported.
- **A flag cannot fix the rollout that introduces it.** A parameter has to be passed
  by a caller that, on the deciding rollout, predates the parameter.
- **Verify a mechanism's existence at the old commit, not at HEAD.**
