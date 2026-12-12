# Verify initial ownership before staging the signed origin

A valid operator signature alone cannot establish which node owned a legacy
agent at the cut, or which signed membership revision was current. The
operator pins an independently reviewed plan that ties the frozen source to
its legacy owner map, signing key, membership genesis and current membership
head. The migration verifies that plan and all origin and membership
evidence before creating a destination database.

The stage records each original signature and payload with the published
agent data in the same writer transaction. It observes the placement and
leaves the agent inactive. The accepted state is a non-writable generation-zero
prefix. The exact signed prefix is required on retries, so a retry cannot
change another origin, supersede a later handoff, or reset active or frozen
authority.

The plan also rejects repeated JSON keys at every depth. A digest pins the
file bytes, so the parser must reject inputs that could give reviewers and
the migration different interpretations of those bytes.
