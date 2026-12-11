# Require the complete sealed range when moving an Antigravity floor

The first two committed rows are insufficient evidence for the epoch
boundary. Independent review placed an exact replay of those two rows at
the proposed boundary, followed by an earlier epoch's output and then the
real sealed range. The reader accepted the replay and assigned the earlier
output to the wrong epoch.

The moved floor now requires consecutive byte proofs all the way through
the last committed cut. The first two witnesses must also occur together
only once in the complete file. Otherwise the reader cannot distinguish
an original boundary from a replay and records one ambiguity audit for
the saved cut. It neither projects rows from the disputed interval nor
jumps to a later candidate. This requirement applies to moved floors. An
already proved floor retains its existing sequential re-anchor behavior.

[Review follow-up: verify the saved seal rather than independent row witnesses](antigravity-epoch-floor-seal-proof.md).
