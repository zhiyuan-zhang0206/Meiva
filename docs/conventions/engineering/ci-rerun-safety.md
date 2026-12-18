# CI retry and concurrency safety

The [CI completion listener](../../../.github/workflows/ci-rerun.yml) may retry
the first attempt once on a current PR or a push verification on `main`. It
checks the current PR head and repository identities, then looks for a runner
loss or an artifact-service error in the failed jobs. Test failures, timeouts
and cancellations without matching infrastructure evidence remain visible.
The retry uses GitHub's failed-jobs endpoint, which also reruns dependents.

PRs share a concurrency group across heads so a push cancels the superseded run.
Main verification groups include the commit SHA so different revisions can
complete independently. A new PR push can arrive between the head read and the
retry call. If the obsolete rerun cancels the newer run, check the newer head
before requesting a manual retry. Scheduled and manual runs remain available
for independent full verification.
