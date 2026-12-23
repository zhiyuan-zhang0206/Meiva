---
name: deconstruct-and-simplify
description: "Rebuilds a design or process from essential requirements. Use when inherited categories, rules, or layers cause recurring exceptions and patches."
---

# Deconstruct and Simplify

Start with the observable behavior the current design must deliver. Trace it
back to the smallest meaningful units of work, fact, or state: a measurement,
an entitlement, a source record, an accountable decision, or a physical
operation. A unit is essential if further removal changes the outcome, breaks
a binding obligation, or discards information needed to decide or recover.
Treat current forms, labels, queues, and interfaces as hypotheses about how to
implement those requirements.

## Question, Delete, Collapse, Optimize

1. **Question.** For each consequential requirement, find its source and a
   concrete case that needs it. Distinguish physical limits, business
   obligations, evidence requirements, and authority from convention and stale
   assumptions. Where the source is unclear, state what would settle it before
   deleting a potentially binding constraint.
2. **Delete.** Remove a step, state, or category with no supported role. Use
   counterexamples, actual consumers, and representative edge cases to check
   what would break. Preserve active promises, historical evidence needed for
   audit, and legitimate recovery or control paths.
3. **Collapse.** Combine representations only when they express the same
   underlying fact or decision. Give that fact one authoritative source and
   derive other views from it. Separate genuinely independent requirements so
   changes to one do not create exceptions in another. Replace a misleading
   abstraction where the same patch keeps spreading to downstream consumers.
4. **Optimize.** Improve the surviving design where measured cost warrants it.
   Compare old and proposed behavior on ordinary cases, meaningful exceptions,
   and failure or recovery paths. Prefer the fewest independent rules needed
   to explain the verified behavior.

In a review process, two forms may ask the same person to restate the same
eligibility ruling. Keep one ruling and derive both views if their consumers
need different formats. Preserve a second judgment if it supplies independent
review required by the policy.

Use [Serious Engineering](../../meiva-serious-engineering/SKILL.md) to validate
software boundaries and transitions, or
[Serious Research](../../meiva-serious-research/SKILL.md) when a proposed
simplification changes what a study can establish. Use
[Speed of Light](../speed-of-light/SKILL.md) when the remaining question is
elapsed delivery time.
