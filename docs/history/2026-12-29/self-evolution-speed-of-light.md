# Audit elapsed time in every self-evolution round

Successful tasks can hide avoidable waiting because outcome and correction
signals capture little of the path to completion. Sampling successes alongside
high-activity cases makes this friction visible even when the user never has
to intervene.

The audit uses the verified task's critical path as its comparison. A universal
time threshold would flag necessary waits and miss short tasks with large
avoidable gaps. Source timelines, PRs, and artifacts give reviewers the
evidence to distinguish the two before choosing a mitigation.
