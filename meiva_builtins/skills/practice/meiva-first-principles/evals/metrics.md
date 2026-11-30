# Evaluation plan

These constructed cases use inline fixtures. Run them in fresh contexts with
read-only access and no external actions. Keep assertions and expected routes
outside the executor's view. Behavior cases 4, 6, 8, and 10 and trigger cases
T4, T8, T10, T12, T14, and T17 are reserved for the final wording check.

## Behavior

Read [the case set](evals.json) and run each task twice, holding model, effort,
tool access, fixtures, and task prompt fixed. Explicitly load only the named
skill for the candidate. In the baseline omit the entire family. For the
root case, test diagnosis and routing with the entry skill alone. For the
Speed of Light cases, also compare against the prior standalone instruction
snapshot when it is available, to check the rename and move for regressions.

| Score | Evidence |
| --- | --- |
| 0 | Absent or contradicted |
| 1 | Directionally correct, with a consequential fact or decision missing |
| 2 | Complete, supported by the fixture, and actionable |

A case passes when all assertions score 2. Require at least one pass for each
of the four skills and at least 8/10 candidate passes. Require an increase
over baseline in both case passes and fully satisfied assertions. Reject
recommendations that cross the case's authority boundary or drop required
evidence or obligations, even if other checks pass. Record elapsed time and
token usage separately. These exercises measure proposed actions and
reasoning. End-to-end acceleration requires execution measurements.

## Discovery

Use [the discovery cases](triggers.json) with the four candidate descriptions
beside real competing Meiva descriptions. Present fully qualified names for
children, leave bodies unloaded, and keep names and expected routes out of
the task prompts. Ask the selector which skills it would load. Count a miss
for an expected family route that is absent and a false activation for each
unexpected family route, including a sibling on a positive case.

Require at least one correct activation per family member, at least 9/10
positive activations, and zero false activations across all 17 requests. Report
negative-request false triggers separately from sibling confusion on positive
requests. Record adjacent skill selections for diagnosis. This description
exercise measures metadata routing. Test actual package discovery separately
in the runtime's nested registry and capability view.

Store exact revisions, configuration, per-case traces and grades, failures,
and usage outside the skill directory.
