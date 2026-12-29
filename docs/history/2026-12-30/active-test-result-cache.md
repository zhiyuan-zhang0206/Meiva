# Reuse verified test results in pull request CI

Use the runner's native inventory and meizel's evidence protocol to select
which test files need execution. A plan and its result have different roles.
The runner first verifies that the plan describes its current checkout and
invocation. The required gate then verifies that every planned miss has
execution evidence.

Static pytest assigns whole files to shards in active mode. When an intended
active shard cannot consume its plan, it runs the complete suite. A failed
artifact download on a single runner can otherwise mix a partial selected
batch with a partial unselected batch and leave some cases unaccounted for.

The scheduled main job keeps full-suite execution because it can detect
unsound cache hits, including inputs the planner failed to model. Its pass
snapshot also seeds new pull requests. Reuse and snapshot publication are
separate decisions: a cache service fault still leaves the required native
verdict and evidence available.

[CI test gate](../../../.github/test-gate.md)
