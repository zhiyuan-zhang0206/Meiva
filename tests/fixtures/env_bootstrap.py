"""Import-time environment isolation for the whole test session (the first plugin).

Loaded first by the repo-root `conftest.py`, and it has to stay first: everything
here runs at IMPORT time, before any project module exists. It redirects
`MEIVA_HOME` to a per-session tmpfs home, pins every cluster-scope value to a test
sentinel, removes the launching process's `MEIVA_` variables, and pins service ports and
the fd limit. Consumer fixtures build their explicit inputs from the owning defaults. `_assert_env_precedes_project_imports` fails the
run when a project module was imported earlier, i.e. when a plugin that imports
project code was listed ahead of this one in the root `conftest.py`.

`tests.fixtures.provisioning` (the throwaway databases and the session hooks)
and every other plugin load after this module and read what it established.
"""

# ruff: noqa: E402 — this file's project imports deliberately sit BELOW the env
# block, because those env vars are read at import time (see the block comment).
# E402's own allowlist happens to permit bare `os.environ` assignments before an
# import, but not the `mkdtemp()` call or the assertion that make the ordering
# correct and enforced. `_assert_env_precedes_project_imports()` checks the real
# invariant — that no project module was imported early — which is stricter than
# what E402 can express here.

import os
import random
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path

# Third-party only. These import no project module, so they are safe above the
# env block; every `base.*` / `meiva.*` import is below it.
import pytest

# meiva:note
# The variables a person or a CI job sets for the test run itself. Every other `MEIVA_` name
# belongs to the process that started pytest and is removed below.
RUNNER_SWITCHES: frozenset[str] = frozenset(
    {"MEIVA_ALLOW_FULL_PYTEST", "MEIVA_LEAK_GUARD", "MEIVA_LIVE_DASHSCOPE_KEY"}
)

# ═══ THIS BLOCK MUST STAY ABOVE EVERY PROJECT IMPORT ═══════════════════════════
#
# Not a style preference — the env vars below are read at IMPORT time by module
# level code, so a project import above them is already too late and nothing
# says so. `_assert_env_precedes_project_imports()` at the end of the block is
# what makes that violation loud instead of invisible.
#
# ── macOS + Homebrew Postgres: the postmaster needs a real locale ──
#
# PostgreSQL's postmaster aborts with "postmaster became multithreaded during
# startup" (HINT: set LC_ALL to a valid locale) on macOS when the locale
# environment is missing: locale init goes through CoreFoundation, which
# spawns a thread, and the postmaster refuses to run multithreaded. The suite
# provisions its own throwaway postmaster via `pg_ctl` (base/cluster/dataplane/pg_tools.py),
# which inherits this process's environment, so pinning LC_ALL here — above
# every project import and any postmaster spawn — fixes every run on a box
# whose shell (session backend / launchd / CI) never set it. Only macOS needs this;
# Linux CI ships its own locale and would fail on a missing en_US.UTF-8.
if sys.platform == "darwin":
    os.environ.setdefault("LC_ALL", "en_US.UTF-8")

# meiva:note
# Tests comparing formatted timestamps or relying on local vs UTC times must see
# a consistent UTC environment regardless of developer machine or CI timezone.
os.environ["TZ"] = "UTC"
if hasattr(time, "tzset"):
    time.tzset()

# meiva:note
# Nothing the launching process carries under `MEIVA_` reaches the suite. An agent session holds
# the socket of the live Host, its agent id and its desktop sockets; the signed permissions helper
# stamps its pid; a login shell can export real credentials. A test that inherited one would act
# on the running deployment, or pass in CI and fail on one machine. The rule is the prefix, not a
# list of names, so a variable added later is covered. `os.environ` is changed in place, so child
# processes start clean too. A test that needs one of these variables sets its own afterwards.
for _name in [name for name in os.environ if name.startswith("MEIVA_")]:
    if _name not in RUNNER_SWITCHES:
        del os.environ[_name]

# ── The unit's home: redirected here, before anything can read it ──
#
# `base.paths.home.resolve_meiva_home` reads `MEIVA_HOME` (else `~/.meiva`)
# every time it is asked; nothing captures it at import. The block still precedes
# every project import, so the home, the cluster sentinels, the machine identity
# and the service ports are all in place before any reader captures them. The
# variable is exported, not set on a fixture, so the subprocesses tests spawn
# (`meiva` CLI, e2e gateway) inherit the same home.
_SESSION_SUFFIX = f"{os.getpid()}_{int(time.time() * 1_000_000)}"
TEST_MEIVA_HOME = Path(tempfile.mkdtemp(prefix=f"meiva_test_home_{_SESSION_SUFFIX}_"))
os.environ["MEIVA_HOME"] = str(TEST_MEIVA_HOME)
# CI keeps the vendored Postgres tree (zonky + pgvector, put in place by
# scripts/ci/vendor_pg_runtime.py) outside the per-session home; linking it in
# makes `pg_tool` resolve the production server build instead of a host apt one.
_CI_VENDORED_RUNTIME_ROOT = os.environ.get("CI_VENDORED_RUNTIME_ROOT")
if _CI_VENDORED_RUNTIME_ROOT:
    (TEST_MEIVA_HOME / "runtime").symlink_to(_CI_VENDORED_RUNTIME_ROOT, target_is_directory=True)

# The suite's secret-bearing servers include the e2e ops daemon, which binds
# non-loopback. The deployment precondition requires a declared mode; overlay
# records the suite's private-network posture.
os.environ["MEIVA_TRANSPORT_ENCRYPTION"] = "overlay"

os.environ["MEIVA_MACHINE_HOST"] = "localhost"
# The session unit's identity: spawn_agent / claim_agent_row read machine_name().
# Subprocess tests inherit it.
os.environ["MEIVA_MACHINE_NAME"] = f"test-{_SESSION_SUFFIX}"

# The gateway address every client-side caller resolves. Pinned unconditionally,
# like the db/redis/secret sentinels above, so the suite resolves the same fake
# gateway everywhere instead of inheriting whatever the box happens to be enrolled
# with.
os.environ["MEIVA_GATEWAY_URL"] = "http://test-gateway.invalid:8000"
# The Agent Host home. Unset it would be `~/.meiva/host`, the live Host of a developer's machine.
os.environ["MEIVA_NODE_HOME"] = str(TEST_MEIVA_HOME / "host")

# Repository providers read the process environment while spawn validation reads
# the cluster `.env` file. Seed every default provider's inert key through both
# channels before project imports so tests can select any registered model.
_TEST_PROVIDER_KEY_ENVS = (
    "DEEPSEEK_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "GLM_API_KEY",
    "MOONSHOT_API_KEY",
    "MIMO_API_KEY",
    "DASHSCOPE_API_KEY",
    "LIQUID_API_KEY",
)
for _provider_key_env in _TEST_PROVIDER_KEY_ENVS:
    os.environ[_provider_key_env] = "sk-test"


def _assert_env_precedes_project_imports() -> None:
    """Fail loudly if a project module was imported above the env block.

    The block's whole contract is ordering, and ordering is exactly the kind of
    thing a later edit breaks silently: move one import up, or add one to a
    module the block already imports, and every assignment above still *runs* —
    it just no longer has any effect on the constants that were bound during that
    earlier import. Nothing fails, the suite goes green, and it quietly runs
    against the user's real home again.

    So assert the precondition instead of documenting it. `tests` itself is
    excluded (it is the package this module lives in); `base` is the one that
    matters, since it is what loads `$MEIVA_HOME/.env`.
    """
    leaked = sorted(
        name
        for name in sys.modules
        if name.split(".")[0] in {"base", "meiva", "agent", "cli", "ops", "services"}
    )
    if leaked:
        raise RuntimeError(
            "tests/fixtures/env_bootstrap.py: a project module was imported before the env block "
            f"finished: {leaked[:5]}{'...' if len(leaked) > 5 else ''}. Everything above "
            "this line sets env vars that are read at IMPORT time — MEIVA_HOME decides "
            "which .env the config boot loads. An import above it silently pins the "
            "suite to the user's real ~/.meiva, production credentials included. Move the import below this assertion, or "
            "list the plugin that imports it after tests.fixtures.env_bootstrap in the "
            "repo-root conftest.py."
        )


_assert_env_precedes_project_imports()

# These owners are settings-free: isolate ports before a subject chooses to boot config.
from base.host.env.health_ports import HEALTH_PORT_OVERRIDES
from base.host.env.port_table import FIXED_PORTS
from base.host.env.tests import port_lease
from base.native_process.os_platform import raise_fd_limit


# meiva:note
# `count` different localhost ports that stay this session's for its whole life.
#
# The lease (`base.host.env.tests.port_lease`) is the host-wide authority, not this
# process's opinion: binding `:0` here and closing the sockets only proved the
# numbers were free while the loop ran, so the same number could be handed to a
# sibling xdist worker — or to a second run of the same shard on this machine — and
# to a fixture of this very process later on. A leased number is refused to every
# other holder while this one lives, and a dead holder frees it.
def _reserve_distinct_ports(count: int) -> list[int]:
    return port_lease.lease_ports(count, rng=random.SystemRandom())


def _pin_setting(field: str, value: object) -> None:
    """Deliver a session pin through the launch environment, including child boots."""
    key = f"MEIVA_{field.upper()}"
    os.environ[key] = str(value)


_HEALTH_PORT_FIELDS = tuple(HEALTH_PORT_OVERRIDES.values())
_ports = iter(_reserve_distinct_ports(len(_HEALTH_PORT_FIELDS) + 6 + len(FIXED_PORTS)))
for _health_port_field in _HEALTH_PORT_FIELDS:
    _pin_setting(_health_port_field, next(_ports))
_pin_setting("gateway_health_url", f"http://127.0.0.1:{next(_ports)}/api/health")
_pin_setting("frontend_healthcheck_url", f"http://127.0.0.1:{next(_ports)}")
_pin_setting("gateway_port", next(_ports))
_pin_setting("browser_cdp_port", next(_ports))
_memory_search_port = next(_ports)
_pin_setting("memory_search_port", _memory_search_port)
_pin_setting("memory_search_uri", f"http://127.0.0.1:{_memory_search_port}")
# The helper's env key signifies a helper child. Its config pin is applied by
# the owner fixture, not exported into every descendant as a spawn context.
permissions_helper_port = next(_ports)
_SESSION_PORTS: dict[str, int] = dict(zip(FIXED_PORTS, _ports, strict=True))

# ── fd budget for detached session children ──
#
# Tests launch PTY service and execution children from this process. The fd
# budget prevents a low inherited limit from blocking those launches.
# (the launchd watchdog chain caps at 256, and a raised limit is load-bearing
# there — `raise_fd_limit` replaced the old runtime fd bump). Called here
# rather than left to the first lazy caller so the budget is in place before any
# test runs.
raise_fd_limit(65536)

# ── The baseline every test is entitled to see ──
#
# Snapshotted HERE, at the end of the env block and before any fixture exists, so
# it holds the environment this file deliberately built and nothing a test or a
# fixture layered on later. `tests/harness/test_home_isolation.py` compares against it to
# catch the leak class that motivated it: a fixture whose scope outlives the
# directory it was written for reassigns a process global and restores it too late,
# so every test collected after that directory keeps running with the wrong value.
# Comparing against a captured baseline rather than against hand-written expected
# values means the check covers whatever keys the leaking fixture touches, including
# ones nobody listed.
#
# Resource fixtures deliver real URLs only within the requesting function's
# window and restore the sentinels before the leak guard compares this baseline.
_PRISTINE_ENV: dict[str, str] = dict(os.environ)


@pytest.fixture(scope="session")
def pristine_env() -> Mapping[str, str]:
    """The environment as of the end of this file's env block, before any fixture ran.

    A fixture rather than an importable constant so the value travels through
    pytest's own channel — this module's import name depends on how the plugin is
    loaded, and a test that reached in by module path would be coupled to it.
    """
    return _PRISTINE_ENV


@pytest.fixture(scope="session")
def distinct_free_ports() -> Callable[[int], list[int]]:
    """`count` different free localhost ports for a test that births a home of its own."""
    return _reserve_distinct_ports


@pytest.fixture(scope="session")
def unused_tcp_port_factory() -> Callable[[], int]:
    """A leased port per call, in place of pytest-asyncio's fixture of this name.

    That one takes a number from the kernel's ephemeral range and releases it, so any outgoing
    connection can hold it before the server under test binds it.
    """
    return lambda: _reserve_distinct_ports(1)[0]


@pytest.fixture
def unused_tcp_port(unused_tcp_port_factory: Callable[[], int]) -> int:
    """One leased port, in place of pytest-asyncio's fixture of this name."""
    return unused_tcp_port_factory()


@pytest.fixture(scope="session")
def session_ports() -> dict[str, int]:
    """One kernel-assigned port per slot of the fixed table, for test homes.

    A fixture for the same reason as `pristine_env`: it travels through pytest's
    own channel instead of a module path that depends on how the plugin loads.
    """
    return dict(_SESSION_PORTS)
