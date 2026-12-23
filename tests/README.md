# Meiva Testing Guidelines

## Quick Start

```bash
# Run all tests: bare pytest collects the top-level tests/
# and every package's own <pkg>/**/tests/ (`testpaths` in pyproject.toml)
.venv/bin/pytest -q

# Run a single module (a package's tests sit inside it)
.venv/bin/pytest tests/components/agent/ -q
.venv/bin/pytest base/packages -q

# Run tests + coverage report (packages come from [tool.coverage.run])
.venv/bin/pytest -q --cov --cov-report=term-missing

# Generate HTML coverage report
.venv/bin/pytest -q --cov --cov-report=html
open htmlcov/index.html
```

## Where to Put Tests

A test lives in a `tests/` directory: the top-level `tests/`, or a package's own
`<pkg>/**/tests/` beside the code it proves. What the test needs decides which:

- **Unit test**: the `tests/` directory of the package it tests
  (`meiva_harness/agent/hooks/tests/test_hooks.py` tests
  `meiva_harness/agent/hooks/_registry.py`).
- **Integration test across packages**: the lowest package that may legally import
  everything the test uses under the repo's import layering.
- **Contract tests that read repository artifacts** (workflows,
  schedules, migrations, `pyproject.toml`, `ui/`): the top-level `tests/`.

A new test in the top-level `tests/` is refused unless it is a UI test, or is registered in
`scripts/structure/tests_location_allowed.py` as `contract` or `integration` with a reason
(`scripts/structure/tests_location.py`, run by the pre-commit hook; `--suggest <file>` names the
package a test belongs in). There is no list of debt to add to: a new test is registered or
refused.

Package `tests/` directories have no `__init__.py` (`--import-mode=importlib`), and
the repo-root `conftest.py` plugins apply to them exactly as to the top-level tree.
The `tests/components/{module}/` directories hold only the registered contract and integration tests. Cross-cutting contracts live in `tests/contracts/`, and test infrastructure checks in `tests/harness/`.

```
tests/
├── {module}/              # Unit tests, directory name corresponds to top-level source module
│   └── test_{file}.py     # One test file per source file
├── integration/           # Integration tests (isolated host processes)
│   └── test_{scenario}.py
├── factories/             # Test data factories
│   ├── messages.py
│   └── state.py
├── fixtures/              # Global fixture plugins (home isolation, guards), loaded by the repo-root conftest.py
└── path_scoped/           # Per-directory fixtures (the former conftests), registered by the `path_scopes.toml` files next to the tests they govern
```

Fixtures that only some directories' tests take (autouse isolation stand-ins, `short_tmp`,
`as_machine`, ...) are not in a `conftest.py`, because a conftest does not follow a test into a
package's `tests/` directory. They live in `tests/path_scoped/`; a `path_scopes.toml` in a test
directory names the fixture modules that apply there (`tests/fixtures/path_scopes.py` reads them
all); a test moved elsewhere gets its file named in the destination directory's `path_scopes.toml`
(that file's docstring says how).

### Directory Mapping

| Source | Test |
|------|------|
| `meiva_harness/agent/hooks/_registry.py` | `meiva_harness/agent/hooks/tests/test_hooks.py` |
| `meiva_harness/agent/graph/exec/node.py` | `meiva_harness/agent/graph/exec/tests/test_exec_output.py` |
| `meiva/shell/` | `tests/components/meiva/sdk/tests/namespaces/shell/test_shell.py` |

If adding a new sub-module (e.g., `meiva/new_module.py`), create `test_new_module.py` in
the package's own `tests/` directory when it has one (`meiva/tests/`), otherwise under
`tests/components/meiva/`.

## Test Naming

```
test_{function_under_test}_{scenario}_{expected_result}
```

Examples:
- `test_generate_summary_returns_summary_and_tail_messages` ✅
- `test_empty_string_content_no_item` ✅
- `test_404_for_unknown_thread` ✅
- `test_1` ❌ (cannot tell what is being tested from the name)

## What Counts as Pass

Each test file should cover:

1. **Happy path** — normal input → normal output
2. **Boundary conditions** — empty input, single element, very large/small values, None
3. **Error paths** — at least one test for each `raise` statement
4. **Branch coverage** — verify that every `if` branch is exercised via coverage report

**Not required to test:**
- `__main__.py` entry points
- empty `__init__.py` files
- `__repr__` / `__str__` pure display methods
- `TYPE_CHECKING` blocks
- `@abstractmethod` declarations

## Fixture Usage

### Mock External Dependencies

```python
from unittest.mock import AsyncMock, MagicMock

def test_my_function():
    mock_llm = AsyncMock(return_value=AIMessage(content="ok"))
    result = await my_function(llm=mock_llm)
    assert result == "ok"
```

### Testing AgentState

```python
from meiva_harness.agent.state import AgentState
from langchain_core.messages import HumanMessage

state = AgentState(messages=[HumanMessage(content="hello")])
```

## Coverage Thresholds

`ci.yml` is the source of truth. The backend has an 85% hard line-coverage
gate across all shards. The frontend has
an 81% hard line-coverage gate.

Each release cycle, an owner re-measures while the gate stays green and raises
the threshold by about one point toward the measured value. Never converge to
100%: line coverage is not quality, so retain a buffer. Per-module numbers live
in the CI coverage report and `coverage.xml`, not here.

## CI Pipeline

```
Push/PR → CI
  ├── backend: pytest + pyright + coverage
  │   coverage output to CI log + xml (can be integrated with external services)
  ├── frontend: eslint + tsc + vitest
  └── e2e gate: Node gateway process tests (accepts success or skipped)
```

Pre-commit runs lint and codegen checks; pre-push runs pyright and frontend
tsc, eslint and the full Vitest suite. Local development tests are targeted;
see the [hook runbook](../docs/conventions/runbook.md#git-hooks-pre-commit--pre-push).

## Host isolation: what a test run may touch

The repo-root `conftest.py` loads the suite's global fixtures as plugins from `tests/fixtures/`
(`env_bootstrap.py` first, then `provisioning.py`, `guards.py`, ...), so they apply to every test in the
repository. Together they redirect the host resources the suite could otherwise
share with the user's live cluster: `$MEIVA_HOME`, every daemon health port, and
the session home (PTY service state lives in the home, so `$MEIVA_HOME` redirects
it too). Each of those works because the resource is addressed
by a value the process reads — redirect the value, redirect the resource. Env
vars are set in `os.environ`, not only on the settings singleton, so subprocesses
inherit them.

**The OS scheduler is the exception, because it cannot be redirected.** launchd
reads one `~/Library/LaunchAgents` per user, and `crontab` edits one table per user. Nothing in the
product registers a job there on its own, and a test never writes to it.

## Fixture scope vs. what the fixture mutates

A fixture's teardown fires at the end of its **scope**, and a process global it
reassigns stays reassigned until then. So a session-scoped fixture that layers env
onto the process and restores it in a `finally` restores nothing on behalf of the
tests that follow it: everything collected after its directory, in the same process,
keeps running with the layered values. Enforced by
`scripts/lint/fixture_scope.py` (hook `lint-fixture-scope`), two rules:

1. **`scope="session"` outside `tests/fixtures/provisioning.py` may not mutate a process global**
   (`os.environ`, a `settings` field, a module global). That plugin is the one
   exemption — the repo-root conftest loads it once per process, so "the session" and "my directory" are the same blast radius.
   Deeper than that, narrow the scope or return the owned value. A session
   fixture that owns only an expensive resource and hands it back through the return
   value is fine and is not flagged.
2. **`scope="package"` requires an `__init__.py` in the directory.**
   `_pytest.fixtures.get_scope_package` looks for a parent `Package` node and
   **returns the session node when it finds none**, with no warning. pytest builds a
   `Package` node only for a directory containing `__init__.py`, so in a package-less
   directory the keyword reads `package` and means `session`.

## Patch the seam, not the module it was imported from

`monkeypatch.setattr("pkg.mod.time.sleep", ...)` does not patch `pkg.mod`. Attribute
paths resolve through, and `pkg.mod.time` **is** the stdlib `time` module object — so
that line replaces `time.sleep` for the whole process, for every test that fixture
covers. The same goes for `mod.subprocess`, `mod.os`, `mod.socket`: a module a file
imported is shared, not owned.

Removing sleep process-wide is not "the tests run faster". Every wall-clock-bounded
retry loop in the product has the shape

```python
deadline = time.monotonic() + timeout
while time.monotonic() < deadline:
    ...
    time.sleep(interval)
```

and it keeps its deadline while losing its only throttle — so it spins at full speed
for the whole bound.

When a test needs control over one operation's clock or transport, pass that
capability through the product's actual input boundary. Verify the public result
or capture the submitted operation. A public readiness call such as
`meiva_meta_harness.cli.commands.probe.probe_service` belongs to its definition owner; replacing a
shared imported module affects every consumer in the process.

The approved [component public contract](../docs/decisions/engineering/design/simplification/2026-10-10-component-public-contracts.md)
makes `_symbol` and `_module` file-local, including tests. Cross-component access
uses an explicitly declared entry module and its definition owner's static
`__all__`. A test's directory or inferred placement does not grant private access.
Removing an underscore, adding a barrel or forwarding a private object through a
test helper does not create a legitimate capability.

The existing patch-target gate still implements its legacy package calculation
during migration. The new public-contract audit fails on known violations and
unresolved recognized inputs; it is not yet an enabled repository gate. A clean
legacy check therefore does not establish the complete component contract.

A related trap: patching a name on the **package** when the
caller imported it directly. A caller that does `from pkg.owner import run`
holds its own binding, so `monkeypatch.setattr(pkg, "run", ...)` never
reaches it — the stub is a silent no-op and the real function runs. Patch the module
that resolves the name, or have the caller look it up dynamically. `monkeypatch` will
not tell you the stub was unused.

`pytest_sessionfinish` fails any run whose peak memory crosses
`_PEAK_MEMORY_CEILING_MB` (6 GiB, far above a healthy run) — a
runaway detector, not a budget. The gauge is `footprint(1)`'s `phys_footprint_peak` on
macOS and `ru_maxrss` on Linux: macOS compresses cold anonymous pages and RSS does not
count them, so `ps`/`ru_maxrss` badly under-report a runaway there. Profile
with `footprint -p <pid>`, never `ps -o rss`.

## Anti-patterns

| Don't | Do |
|------|-----|
| `time.sleep(n)` | `asyncio.sleep(0)` or mock |
| `monkeypatch.setattr("pkg.mod.time.sleep", ...)` — edits the stdlib module process-wide | Lift the decision into a pure plan function and give the waiting shell its interval as a parameter; see `python-conventions.md`, "Tests do not patch" |
| Stub a name on the package when the caller did `from ... import name` | Patch the module that resolves it — a missed stub is silent |
| Share state between tests | Each test independent, using fixture for initial state |
| Wrap test body with `try-except` | Let pytest fail naturally |
| Test against production environment | conftest already isolates the test home |
| Session-scoped fixture that sets env and restores it | Scope it to the directory it serves (see above) |
| Write `test_1`, `test_2` | Use meaningful names |
| Only test happy path | Cover boundary + error paths |
