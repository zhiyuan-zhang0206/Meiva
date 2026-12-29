# Use runner evidence for test cache shadow mode

The first shadow mode established that GitHub could transport and reuse a
snapshot. Meizel 0.17's protocol can verify a test-file pass against the real
inventory, runner environment and source snapshot. This matters because the
same commit can run with a different runtime or against generated inputs.

Both shadow planners run alongside their corresponding test jobs. The jobs
sample the source at both runner boundaries, while the separate report jobs
compare the resulting attestations and JUnit files with the plan. This
preserves the required test verdict and avoids waiting for cache restores on
the test path. Frontend uses the existing JUnit output because its paths are
package-relative and portable across checkouts.

The pytest reporter waits for all five shards because file-level cache outcomes
must account for every testcase from that file. The v2 protocol owns the
classification of passed, failed and incomplete files. Meiva supplies the
evidence and publishes passes only after strict verification.

[CI test gate](../../../.github/test-gate.md)

The next rollout enables [verified reuse in pull requests](../2026-12-30/active-test-result-cache.md)
and retains full execution on the nightly run.
