# 0004 — Isolation that one command can undo is a convention, not a boundary

## Summary

A client was refused with `WRONGPASS invalid username-password pair`, and the shared
Redis server was restarted to fix it. The credentials were wrong; the server was
fine. Restarting could not repair a wrong password, and it did the one thing that
mattered: every cluster's Redis ACL user lived only in that shared server's memory,
so the restart wiped all of them. Production went down while the gateway's own HTTP
health stayed green.

Two facts multiplied. A credentials error was read as a server error. And one box
ran one Redis for every cluster on it, so a preview-scoped remedy had
production-scoped reach. The guardrail was architectural: each cluster owned its own
data services under its own home, so the same mistake could only reach one cluster.

## Root cause

The trigger was a diagnosis. `WRONGPASS` is a statement about the credential
presented, not about the server's health, and no restart of any server can change
which password a client sends. The restart had no causal path to the symptom at all.

The blast radius was the architecture. Isolation between clusters on one box was
*logical*: a database name, a Redis index, a channel prefix and an ACL user, each
correct only as long as its configuration was. A service manager addresses the box,
and the box was the real unit. Nothing in the command or the shell made that
visible.

Underneath both sat a state-durability mismatch. The server password lived in a
config file and survived a restart, while the ACL users existed only in server
memory. The remedy that is harmless for one is destructive for the other.

Why every safety net missed it:

- **Monitoring.** The HTTP health check did not depend on Redis authentication, so it
  certified a cluster whose agents were all failing.
- **The documentation.** A paragraph warned against restarting shared services. Asking
  an operator to remember something mid-incident is the weakest form of guardrail.
- **The command surface.** A box-level service manager has no concept of which cluster
  is asking, so there was no place to put a check.
- **The rotation.** The wrong password existed because a rotation had not been carried
  to every consumer. That is the trigger, not the reach.

## Guardrails added

- **A data plane per cluster.** Restarting a cluster's server became a
  cluster-scoped act because the server *belongs* to one cluster, not because the
  operator aimed carefully.
- **Re-affirm runtime state.** The ACL user was re-provisioned on every start and by
  a recurring health check that authenticates as the cluster, ordered ahead of every
  service that depends on it.

**Still unguarded, deliberately.** No mechanism stops an operator from restarting the
wrong thing. What stops it from mattering is that there is no longer a shared thing
to restart.

## Lessons

- **A credentials error is not a server error.** Restarting the server cannot change
  what a client sends; its only reliable effect is on whatever state the server holds
  in memory.
- **Isolation that one command can undo is a convention, not a boundary.** Prefer the
  structural version (a separate instance, a separate home) over discriminators kept
  correct by configuration.
- **A health check that does not depend on what it certifies stays green through the
  outage.** A check earns its name only by exercising the dependency it vouches for.
- **State with no persistence is destroyed by the standard remedy for everything
  else.** Persist it, or make re-affirming it automatic and frequent.
- **A rotated secret that some config still holds is split-brain.** See
  [the security practice](../../meiva_builtins/skills/practice/meiva-serious-engineering/practices/security/SKILL.md).

The first three are condensed in
[`conventions/defensive-patterns.md`](../conventions/defensive-patterns.md).
