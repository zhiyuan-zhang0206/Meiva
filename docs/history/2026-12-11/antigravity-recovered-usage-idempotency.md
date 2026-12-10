# Recover Antigravity usage by planner identity

A file offset identifies an observation. Antigravity can append a second
observation of the same planner step, either as a revision or as an exact
replay. Assigning a call to each offset charged replays again. Keeping only
the first observation discarded metering added to an incomplete step.
Recovery uses the existing record identity for step membership and preserves
first appearance order for call IDs. Within a step it prefers a complete
sample and then one with explicit cache metering. File order breaks ties among
distinct samples. Exact replays cannot restore an older sample.

Rows without provider identity use only their witnessed byte digest to
recognize replays. Distinct bytes remain separate evidence and generate a
structured warning that identifies the receipt. Repaired cuts still require
the record scanner to prove its historical row positions. If a rewrite and
an identityless replay make those positions ambiguous in the same cut, the
scanner defers and audits the ambiguity. The recovery regression also
exercises identityless replay appended after a successful prefix repair.

The recovery consumer uses the verified cut available at settlement.
Previously frozen receipts keep their original accounting evidence.
