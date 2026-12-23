# Test Fixtures — Root Plugins

## What it is

Every test runs with a private `MEIVA_HOME` and lightweight autouse host guards. Plugins under
`tests/fixtures/`, loaded by the repo-root `conftest.py` (`pytest_plugins` and a
fixture re-export: [Root Conftest Fixture Re-export](root-conftest.md)), apply to every package's tests. Suite overview: [Test Suite](../tests.md).

## Core mechanisms

### Plugin roster and load order
- `env_bootstrap` — import-time environment isolation and the session-wide runtime pins (including `TZ=UTC` via `time.tzset()`); loads **first**
- `leak_guard` — names the test that leaves process-global state different (environment, module attributes, cwd, signal handlers); loads **second**, so its fixture sets up first and compares last, after every function-scoped fixture's undo. Warn by default; findings reach CI through the shard JUnit reports: [Test Leak Guard — Root Plugin](../test-leak-guard/test-leak-guard.md)
- `identity_restore` — restores the SDK consumer's explicit `meiva.context` process slot through `sdk_identity`, so the hundreds of tests that call `pin_agent(...)` (`meiva.tests.fixtures.pin_agent`) need no undo; loads **third**, right after the guard: [Test Leak Guard — Root Plugin](../test-leak-guard/test-leak-guard.md)
- `plugin_registrations` — per-test reset of plugin registrations
- `static_environment` — hook-only static process ownership; loads before its consumer `provisioning`
- `provisioning` — session hooks: full-run guard, runaway-memory check and home cleanup
- `guards` — autouse host guards and the `stub_everywhere` helper
- `path_scopes` — registers component-owned fixture modules and the remaining `tests/path_scoped/` modules for the paths the `path_scopes.toml` files name (`PATH_SCOPES`, below); a plugin with hooks only, it adds no fixture of its own
- `_asyncio_stall_probe`, `collection_guard` — hook-only plugins (stall forensics; one collector node per directory)
- `pytester` — opt-in subprocess harness; no autouse fixtures
- **List order is load order and is load-bearing.** `leak_guard` precedes function isolation so it compares after restoration.

### Consumer-local opt-in capabilities

Capability ownership: [Opt-in Unit Capabilities](../../fixtures/unit/docs/unit-fixtures.md).

### Path-scoped fixtures

Existing fixture visibility and migration constraints: [Path-scoped Test Fixtures](path-scopes.md).

### Isolation invariants
- Configuration ownership and delivered catalog projections: [Configuration Boot and Catalog Projections](catalog-boot.md).
- The pytest entry captures one immutable `LoadedCommit` in its stash.
- A family of autouse **host-resource guards** makes "don't touch the host" the
  default: permissions-helper native effects and `os.exec*`. Tests of those boundaries explicitly supply their own doubles or
  opt into an isolated native proof with owned cleanup. The `os.exec*` guard
  protects the test runner itself from process replacement.
- Plugin installation restoration and early host-environment cleanup: [Plugin and startup fixture isolation](plugin-isolation.md).

History-dump boot isolation: [History-dump test isolation](history-dump-isolation.md).

Static execution ownership and CI artifacts: [Static Test Environment](../../fixtures/docs/static-environment.md).

Large test modules keep shared fixtures and test doubles in their existing owner.
Additional cases live in responsibility subdirectories, import those helpers
explicitly, and carry the same `path_scopes.toml` fixture dependencies. Module
marks and repository-root lookups follow the moved cases; no size baseline is
needed to collect or execute them.

Related test premise: [Additional agent fixture cleanup](agent-cleanup.md).
