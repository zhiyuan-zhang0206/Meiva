<!-- Template for a postmortems/ entry. Copy to NNNN-<kebab-title>.md (next free
number, zero-padded to four digits), fill the sections, delete this comment.

postmortems/ answers ONE question no other axis owns: **why did a failure
escape** — what broke, why every safety net missed it, and what guardrail now
prevents the class. It is not a bug log. The entry bar is all three at once:

  - SUBTLE     — the mechanism had to be re-derived the hard way; reading the
                 diff does not explain it.
  - SYSTEMIC   — it escaped through a gap in the tests, the tooling, or the
                 conventions, not through one person's slip.
  - COSTLY     — rediscovering it costs hours, or a production incident.

A routine bug that a test caught stays in git history. If you are unsure, it
does not qualify.

A postmortem holds NO OPERATIONAL DATA. This repository is public: write the
mechanism, why the safety nets missed it, and the guardrail. Leave out the
timeline, dates, host names, process and agent numbers, paths of a real
deployment, and numbers measured on one. Keep that record in private storage.

The analysis is not rewritten to match today's code — the same rule decisions/
follows. Current-state facts live on the other axes: what the
system is now goes in the OKF node, the rule you extracted goes in
conventions/defensive-patterns.md, the procedure goes in a skill. Link out to
those; do not restate them here.

Because of that, `scripts/content_lint/check_doc_references.py` skips this
directory: naming the flag, file, or command that existed AT INCIDENT TIME is
the record working as intended. That also means nothing checks your links, so
cite only what a reader can open.

The pipeline: a postmortem produces guardrails; the guardrails that generalize
condense into one rule in conventions/defensive-patterns.md. A postmortem
whose lesson generalizes and does NOT appear there is only half filed. -->

# NNNN — <Title: the rule, stated as a claim>

## Summary

<!-- Thirty seconds. What broke, the one-sentence mechanism, and the guardrail
that now exists. A reader who stops here must still come away with the rule. -->

## Root cause

<!-- The mechanism, not the symptom. Name the specific code path, seam, or
assumption. Then the escape analysis, which is the part that earns the entry:
for each safety net that SHOULD have caught this — test, lint, review,
convention — say why it did not. -->

## Guardrails added

<!-- What now prevents the class, each pointing at the thing that enforces it:
a test, a lint, a code path, a convention. State plainly which parts remain
unguarded and rely on the rule alone — an overstated guardrail is worse than an
absent one. -->

## Lessons

<!-- The generalizable rules, one per bullet, written so they apply outside this
incident. Whatever belongs to every reader (not just this subsystem) is then
condensed into conventions/defensive-patterns.md — link the entry from here. -->
