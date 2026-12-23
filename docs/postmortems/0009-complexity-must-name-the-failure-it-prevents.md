# 0009 — Complexity must name the failure it prevents

## Summary

A unified cluster lifecycle replaced a simple in-place updater with retained release
images, a frozen handoff between images, a fleet coordinator, a new database write
generation per release, and a capability per remote runner. It took a very large
branch, many review rounds and repeated VM rehearsals, and it blocked other work.
After it landed, production could use none of its release path: the path refused
networked fleets, and the only real deployment was one. Production kept updating
through a script: stop every unit, check out an exact commit, sync, and start.

The mechanism was not one bug. The design was sized to an idealized threat model and
an idealized end state. It was never compared against prior art or against the
simplest sufficient alternative. Every safety net judged whether the code matched the
design; none judged whether the design had to exist.

The guardrail is a design rule. Before a new subsystem, write down the failures it
must prevent at this system's real scale, the established tools that solve the same
problem, and the simplest sufficient design. Every further mechanism must name the
failure it prevents.

## Root cause

No requirement statement fixed how far the problem had to be solved. The real need
was to update a small, personally operated cluster safely, with its operator present.
The design answered a much larger question: a self-healing, zero-trust fleet release
for units that may crash, sleep, or be compromised at any moment. The threat model
grew by accretion:

- a stale writer might exist, so the database fences it by credential;
- a unit might be compromised, so each unit holds its own capability;
- the operator might crash anywhere, so every step journals and resumes.

Each addition was defensible alone. None was asked whether that failure had ever
happened here, or what it would cost to handle it by hand when it did.

Why every safety net missed it:

- **Design review.** No design document had a prior-art section or a
  simplest-alternative section. Nearly every concern has a standard answer:
  - release directories with a switched pointer (Capistrano);
  - push-based orchestration over SSH (Ansible, pyinfra);
  - a schema-version check at startup (Flyway, Alembic);
  - a minimum-supported-version gate against stale clients;
  - expand-contract migrations with old and new code coexisting.

  Fencing tokens come from distributed locking, where a stale leader corrupts data.
  Deployment practice usually assumes compatibility between adjacent versions
  instead.
- **Code review.** Reviewers asked whether the implementation matched the design and
  was correct. None had a mandate to ask whether a subsystem could be deleted and
  handled on site instead. Reviews found real bugs, and each fix added mechanism.
- **Tests.** The fleet tests stubbed the unit side at the process boundary. The
  networked path was green in CI while being unreachable on the only topology in use.
- **Rehearsals.** The feedback loop was too slow to question the design, and each
  round fed more findings back into more code. When the cutover finally ran, the
  problems that blocked it were bypassed on the spot without a code change.
- **Process.** The implementer took over a design that was already fixed and set the
  goal as "land this", without re-deriving the requirements. Sunk cost grew with
  every round and made the question harder to ask.
- **Change shape.** One-time migration code and long-term mechanisms shared one pull
  request, so the migration's complexity leaked into long-term code and multiplied
  the review surface.

## Guardrails added

- The [design practice](../../meiva_builtins/skills/practice/meiva-serious-engineering/practices/design/SKILL.md)
  gained the principle "Prior Art and the Simplest Sufficient Design First", a
  checklist item, and the anti-pattern "Reinventing the Commodity Layer".
- [`conventions/defensive-patterns.md`](../conventions/defensive-patterns.md#complexity-must-name-the-failure-it-prevents)
  gained "Complexity must name the failure it prevents".
- Unguarded: no lint or test can enforce this. It relies on design documents and
  reviews applying the rule.

## Lessons

- Write down how far a problem must be solved, at the system's real scale, before
  designing it. A threat model that is not written down grows by accretion.
- For a commodity concern, start from how established tools solve it. Deviate only
  for a constraint that is specific to this system and stated in writing.
- Every mechanism must name the failure it prevents: one that has happened, or a
  credible one that the simplest design cannot handle by hand when it occurs. A
  mechanism that cannot name one is cost.
- Make the simplest path run end to end on the real topology before adding breadth. A
  path exercised only through stubs has not been built.
- Review for necessity as well as correctness: can this be deleted, and what would
  handle the case on site?
- When taking over a design, re-derive its requirements before continuing it.
- Keep one-time migrations out of the long-term change, and delete them after use.
