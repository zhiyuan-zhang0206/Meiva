# 0003 — "Touched areas" is not the blast radius

## Summary

A change added one member to an enum in a shared module. The pre-push tests were
chosen the natural way, from the directories where the edits were, and were all
green. CI then failed on a consumer's test that asserts its shown and hidden sets
together equal the whole enum: a deliberate forcing function that lives in the
*consumer's* test file, precisely so that adding a member cannot skip the decision.
Edit adjacency will never find a guard that is placed on purpose where the edit is
not.

## Root cause

Two facts multiply.

First, a shared module sits at the bottom of the import layering, so a change there
is by construction visible to every layer above. There is no such thing as a local
change to it.

Second, this repository uses hardcoded exhaustiveness assertions over enums and
field sets as **review forcing functions**. A forcing function is placed at the
point where the *decision* must be made, which is the consumer, not the definition.
Its value comes from being somewhere the author of the enum change was not looking.

So the heuristic "run the tests near your edits" is not merely incomplete here; it
is anti-correlated with where these guards live.

Why every safety net missed it:

- **The convention itself.** "Run pytest for touched areas" is right; the failure is
  in resolving "area" to "directory of the diff".
- **The local test run.** Green, and honestly so. It ran what it was asked to run.
- **The type checker.** Adding an enum member is type-correct everywhere. Only the
  runtime set comparison notices.
- **Review.** The reviewer sees a one-line enum addition. The guard that objects is
  in a file the diff does not touch.

## Guardrails added

- **The rule, scoped to the trigger**: a change to a shared module selects its tests
  by dependency, not by directory. It is condensed in
  [`conventions/defensive-patterns.md`](../conventions/defensive-patterns.md).
- **A cheap pre-check for the enum case**:
  `grep -rn "set(<EnumName>)\|list(<EnumName>)"` over the tests finds the hardcoded
  guards. It is a narrowing aid, not a substitute.
- **A lint for the cross-language half**: where a boundary is stable enough to name,
  such as an enum that a frontend dispatch must handle, a pre-commit check closes the
  gap mechanically.

**Still unguarded, deliberately.** Hardcoded exhaustiveness guards are worth their
cost precisely because they are hardcoded. A set derived from its source needs
nothing, because it can never go stale.

## Lessons

- **The blast radius of a change is where its consumers' guards live, not where its
  lines are.**
- **A forcing function is placed where you are not looking — that is its job.** Any
  selection heuristic keyed on edit adjacency is structurally blind to it.
- **When a convention says "the areas you touched", resolve "area" by dependency,
  not by directory.**
- **Prefer a mechanical guard when the boundary is nameable.** Where a lint can be
  written, it beats a rule someone has to remember.
