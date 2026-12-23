# 0006 — An editable install is a cross-checkout pointer

## Summary

A worktree command inherited the production `VIRTUAL_ENV`, so `uv pip install -e .`
rewrote production's editable pointer to name the disposable worktree. Deleting that
worktree left every production interpreter importing through a dangling pointer, and
agents lost `execute_code`. The lasting rule is that an editable install belongs to
whichever virtualenv is active, not whichever tree the shell is in. Lifecycle
convergence asserts and repairs that pointer, and worktree operations must clear
`VIRTUAL_ENV` explicitly.

## Root cause

The isolation model covered homes, data planes, service checkout anchors and
worktree-local virtualenvs, but it treated editable installation as if `cwd` selected
its destination. It does not: `VIRTUAL_ENV` selected a different, long-lived
environment, and editable installation mutates a plain path file inside that
environment. The worktree and production therefore shared one mutable
import-authority seam despite being isolated everywhere else.

The damage was latent. While the worktree still existed, imports kept working;
routine cleanup of the worktree is what broke them.

Why every safety net missed it:

- No start assertion compared the pointer with the installed source root, so the
  corrupt state was valid to every lifecycle check.
- Worktree guidance said to use the local `.venv` but did not require clearing an
  inherited `VIRTUAL_ENV`, leaving correctness to shell history.
- Cleanup checked live processes anchored under a worktree, but not long-lived
  virtualenv pointers that would dangle after deletion.
- Tests established that a worktree's own pointer was legal; none injected a worktree
  target into a long-lived virtualenv and proved it was repaired.
- Making the pointer read-only contained accidental rewrites but conflicted with
  legitimate dependency syncs, so it could not stand alone.

## Guardrails added

- Lifecycle convergence accepts only the exact stable source root, repairs a poisoned
  production pointer and logs a warning. A worktree's own legal pointer is skipped.
- Every dependency sync opens one narrow permission window and restores the exact
  original mode in `finally`, including after a failed sync.
- Regression tests cover a missing target, a real worktree target, worktree isolation
  and failed syncs.
- The runbook requires `env -u VIRTUAL_ENV` and an inspection of long-lived pointers
  before a worktree is deleted.

A development clone's own long-lived virtualenv is not repaired automatically; the
pre-deletion inspection is its guard. The rollout that first delivers this protection
is also governed by
[the first-rollout rule](0001-a-rollout-cannot-deliver-its-own-protection.md).

## Lessons

- A mutable pointer crossing an isolation boundary defeats the directories and
  databases isolated around it; assert the pointer at the long-lived consumer.
- Environment-selected tools need explicit environment hygiene. `cd` is not an
  authority boundary.
- Before deleting a source tree, inspect durable references to it, not only live
  processes currently anchored under it.
- Write protection is a containment layer, not an update strategy; legitimate
  mutation needs a narrow, exception-safe permission window.

The general rule is condensed in
[`conventions/defensive-patterns.md`](../conventions/defensive-patterns.md).
