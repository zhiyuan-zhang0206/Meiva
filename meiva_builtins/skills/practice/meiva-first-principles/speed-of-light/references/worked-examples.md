# Worked examples

These estimates illustrate the reasoning with assumed or measured inputs for
each example. Use task-specific observations for actual timing claims.

## Research and analysis

A source retrieval takes 5 minutes and a local data audit takes 8 minutes.
A comparison needs both and takes 12 minutes. With independent resources the
modeled floor is 20 minutes (max of 5 and 8, then 12). Start both inputs now.
A 31-minute run had a 3-minute gap before the comparison and placed all work
in sequence. The known losses are 5 minutes of missed overlap and 3 minutes of
idle time. The remaining 3 minutes need more evidence. Keep the held-out data
sealed and apply the study's original evidence checks to any result reported.

## Writing and product design

Interview slots are scarce, and prototype copy depends on one unresolved policy
choice. Build a reversible prototype around settled behavior while auditing
claims against primary sources. Prepare both variants of the disputed copy if
that lets a test-ready prototype follow the policy decision immediately.
Measure the interval from decision to the first inspected usability session.
Retain any required approval for a public claim. Consent and participant
availability constrain the first real session; an internal weekly review date
matters only if it satisfies a binding prerequisite.

## Operations and coordination

Recovery needs a transfer, a read-back check, and authorized cutover. Start the
transfer while independent operators prepare the rollback and gather service
health evidence. The read-back depends on transfer completion. A completion
notification can release it without a polling delay. The decision owner can
review readiness criteria while the data moves and decide cutover after seeing
the read-back result. Keep a single decision record instead of asking each
operator to relay the same state. A bottleneck moves if downloads compete for
bandwidth or the decision owner is unavailable; measure the new path before
adding more workers.

## Software delivery

A change must build before an end-to-end smoke test can run. A rehearsal put
those stages at 9 and 6 minutes. Contract checks take 4 minutes on an
independent runner and can start at the same time as the build. Under those
conditions, the modeled floor for verified change evidence is 15 minutes.
Trigger the smoke test from successful artifact publication and check the
artifact's revision in its result. If both checks share a single runner,
derive a new schedule using that runner's capacity. Keep any required release
approval at the release boundary.
