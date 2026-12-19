# Configuration Boot and Catalog Projections

Root fixture roster: [Test Fixtures — Root Plugins](test-fixtures.md).

# Configuration Boot and Catalog Projections

Root fixture roster: [Test Fixtures — Root Plugins](test-fixtures.md).

## Requested configuration

- There is no process-global configuration boot: `base/config` is retired. A test builds each
  reader's values explicitly from the owning defaults in
  `base/host/env/tests/configuration.py` (`defaults`, `setting_values`) or from its own launch
  mapping. SDK consumers bind `meiva.tests.fixtures.sdk` locally for context and recorder
  isolation. SDK operation tests opt into `sdk_model_owner`; installer preconditions and settings
  stay separate.

## Session boot

`tests/fixtures/env_bootstrap.py` sets the session's environment-isolation pins (test home,
cluster sentinels, ports and machine identity) before any project import; no home `.env` is read.
Catalog/authority subprocess tests receive explicit homes, roles and projections, including
missing/invalid packets.

Collection precedes session fixture setup. The provider roster matrix therefore
reads its real catalog in one bounded child per collecting process with a bare
scratch home and an explicit environment. Two test modules each take alternating
entries from that roster so file-based scheduling can run them in parallel.
Pytest expands and reports every model separately; collection neither installs
parent-process policy nor reads global settings.


## Import isolation

- **`env_bootstrap.py` stays first in root `pytest_plugins`, with environment isolation before every project import.** Importing a project module first would capture the operator's production home and replace test sentinels. `_assert_env_precedes_project_imports()` rejects early imports; `tests/harness/test_home_isolation.py` verifies the result independently.
