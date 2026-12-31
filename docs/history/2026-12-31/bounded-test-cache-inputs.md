# Bounded inputs for cached test results

A static test can earn a reusable pass when the planner can trace the files
it depends on and determine which cases are registered. Use repository-relative
anchors for checked-in inputs and register cases from their labels and literal
parameters. Build test doubles and expected values inside those cases.

The assertion and its input set are the contract. Source scans that must
discover new policy violations and cases taken from an evolving shared fixture
still need to read the whole input. Runner environment and process probes
still need to observe the process that ran. Preserve those behaviors when the
planner must leave a file uncached.

See [static test cache inputs](../2026-12-30/static-test-cache-inputs.md) and
[the CI test gate](../../../.github/test-gate.md#test-result-cache).
