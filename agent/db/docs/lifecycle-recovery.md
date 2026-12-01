# Lifecycle Settlement

The hosted runner admits a turn under the agent's ownership lock when its inbox has wakeable
pending work or a claimed row to recover. A passive note can accompany a real wake. A stale
wake by itself leaves the row idle. Native writes its standing head when it first handles input.

A restart is claimed at the turn boundary. `apply_hosted_lifecycle` applies the restart and marks
the command done in one transaction, fenced by the incarnation's owner and generation. The
next turn can claim eligible work under the successor incarnation. Stored terminate commands
remain readable for historical recovery, including the fence against pending input that
predates a completed external terminate.

The regular delivery path wakes an idle agent using the committed inbound's identity. Placement
and pause checks still apply. A permanent provider rejection blocks background wakes until
an operator restart or fresh chat clears the breaker. A fatal stamp records the first unresolved
failure even if settlement is delayed. A completed turn clears that stamp.

- [Hosted ownership](../../ownership/hosted.py)
- [Inbound wake](../../../base/agents/inbox/wake.py)
