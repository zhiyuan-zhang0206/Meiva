# Static Test Environment

`pytest --test-environment=static` runs every backend test file that
`meizel` derives into the `static` lane (`python -m meizel tests --lane static`,
backed by `meizel.checkout.lanes_at` and cached in
`<git-common-dir>/meizel-scan-cache-v1.sqlite3`). There is no manual
`STATIC_TEST_PATHS` or `NATIVE_TEST_PATHS` list to maintain.

`meizel.test_graph.lanes` classifies each collectable test file deterministically
from its AST, fixture-resolution scope (`conftest.py` ancestors, `pytest_plugins`,
`path_scopes.toml` declarations, and re-exported fixtures), and transitive module
dependency closure:

- Any test that carries a host/serial marker (`requires_host`, `flaky`,
  `native_permissions_helper`), performs an unresolvable dynamic fixture or module
  load, or matches the fixture and module lists under `[test-graph]` in
  `meizel.policy.toml` is classified `native`.
- Every remaining collectable backend test file is classified `static` —
  including all `meizel` compiler contracts, pure unit suites and the static
  environment selection canary (`test_static_environment_selection.py`).

Mixed `tests/` directories partition cleanly at the file level: in default whole-lane
runs, `--test-environment=static` collects only derived static files while skipping
native siblings and native-only subtrees, and `--omit-static-tests` collects only
derived native files. Explicit CLI paths passed to `--test-environment=static` must
resolve inside the checkout without symlink traversal to either a derived static test
file or a directory containing static tests and zero native tests; mixed parents,
native siblings, and escaping symlinks fail closed before execution.

This process refuses outbound external network socket connections and DNS lookups
(`refuse_external_network`, while preserving `AF_UNIX`, `socketpair`, and loopback
addresses). Private-home, identity, plugin, leak and host-effect guards remain
active for the entire process.

Required CI runs this lane inside `backend-static-tests` (4 shards on full runs,
or 1 shard filtered to selected static files on `SELECTED` pull requests) with four xdist
workers, using `--dist=loadfile` to keep whole test files on a single worker and
avoid duplicate module fixture calculations across workers, each retaining the
process-lifetime isolation guards. JUnit validation, executed counts
and combined coverage include all workers. Unhandled test-thread exceptions are errors
in the actual CI command.
The job installs Python and Node dependencies (with frontend pnpm dependencies for
TypeScript compiler contracts) without browser setup. The `backend-static` job checks lint and types alongside the separate structure job.
The required backend aggregator checks both jobs. Native full, selected and flaky commands use
`--omit-static-tests` from the same `meizel` owner; combined counts and coverage include
the static artifacts. Local pytest remains native unless explicitly selected.

Isolation plugins: [Test Fixtures — Root Plugins](../../docs/test-fixtures/test-fixtures.md).
