# 0002 — A "DB is down" test that patches one seam is testing nothing

## Summary

Regression tests were written to prove that a health check no longer reaches the
database. They faked "the DB is down" by patching the single helper the *new* code
calls. The suite provisioned a real throwaway database per session, so every other
route to it stayed live, and the deleted implementation had used one of those other
routes. The tests would have gone green against the exact bug they were written to
catch. The fix has two parts: patch every route rather than the one in fashion, and
prove the test red by stashing the implementation before believing it green.

## Root cause

The suite ran real SQL against a real server by design. The consequence is that
absence of a database is never the ambient condition. A test has to manufacture it,
and it is only as complete as the set of doors it closes.

The database module exposed two doors: a single connection and a pool. A fixture
that names one has not made a statement about the database. It has made a statement
about which helper the code under test happened to pick, and that is an
implementation detail that moves under it. The removed code used the other door,
found an empty table, and succeeded, so the test reported that the database had not
been touched.

Why every safety net missed it:

- **The tests themselves.** They passed. A green result from a test that cannot go
  red is indistinguishable from a green result that means something.
- **Coverage.** The lines executed. Coverage counts execution, not the ability of an
  assertion to fail.
- **Review.** Patching `pool` beside a change that uses `pool` reads as exactly
  right. Recognizing the gap requires knowing both that the deleted code used
  `connect` and that the suite has a live server behind it.
- **The kind of suite.** In a suite that mocks the database wholesale this class
  does not exist. It is specific to a suite that provisions real infrastructure,
  which is otherwise the better choice.

What caught it was the ordinary check: stash the implementation, re-run, and see
whether the test turns red.

## Guardrails added

- **The fixtures close every door.** One fixture fails the test on any database
  access and one raises on any access; each patches every route.
- **CI points data-plane addresses at unreachable ports**, so a test that quietly
  dials a real data plane fails loudly.
- **The rules, written down**: the `prove a guard red` and `a dead dependency is a
  fact about the dependency` entries in
  [`conventions/defensive-patterns.md`](../conventions/defensive-patterns.md).

**Still unguarded, deliberately.** No lint can tell a complete dependency-outage
fixture from a partial one. The enforcement is the red-before step, which costs one
stash and one re-run.

## Lessons

- **A test asserting behavior under a dead dependency must kill every route to it**,
  not the route the current implementation happens to take.
- **Prove it red.** A test that passes against both the old and the new
  implementation is not testing what its name says.
- **A suite that provisions real infrastructure inverts the default.** Mocked suites
  fail closed: an unmocked call blows up. Real-infrastructure suites fail *open*: an
  unmocked call succeeds against an empty table.
- **An empty table is a successful query.** "It returned nothing" and "it could not
  reach the database" are different facts.
