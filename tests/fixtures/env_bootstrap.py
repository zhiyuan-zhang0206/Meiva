"""Import-time environment isolation for the whole test session (the first plugin).

Loaded first by the repo-root `conftest.py`, and it has to stay first: everything
here runs at IMPORT time, before any project module exists. It redirects
`MEIVA_HOME` to a per-session tmpfs home, pins every cluster-scope value to a test
sentinel, scrubs the operator's ambient environment, and pins service ports and the fd
limit. Consumer fixtures build their explicit inputs from the owning defaults. `_assert_env_precedes_project_imports` fails the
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

import hashlib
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
# The credentials this bootstrap found in its own environment, by name and by DIGEST of the
# value each carried. `survived_credential_names()` is what fails a run in which one of them
# still holds the launching process's value: the symptom it prevents is two unrelated tests
# reddening on one developer's box while CI stays green (#5532, MEIVA_API_TOKEN).
#
# The value is digested, never kept — a snapshot that kept it would be the leak it guards
# against. Digested rather than listed, because a list can only name the credentials someone
# remembered: this way the block below decides each name it recognizes and the rest arrive
# as one failing test that names them, instead of as a suite that quietly behaves
# differently where a launcher's environment reached it.
#
# A credential is a whole name element, never a substring: `MEIVA_API_TOKEN`,
# `MEIVA_CLUSTER_SECRET`, `MEIVA_DB_CAPABILITY_KEY` are credentials;
# `MEIVA_REPLY_SUGGESTION_MAX_INPUT_TOKENS` is a budget — a rule that called
# it a credential would teach the reader to ignore this one. `MEIVA_PROCESS_PROFILE`
# is no credential and rides along anyway: it names which profile the LAUNCHER ran, and the
# suite always runs with none.
_CREDENTIAL_NAME_ELEMENTS: frozenset[str] = frozenset(
    {"TOKEN", "SECRET", "PASSWORD", "KEY", "PROFILE"}
)


def is_credential_name(name: str) -> bool:
    return name.startswith("MEIVA_") and not _CREDENTIAL_NAME_ELEMENTS.isdisjoint(name.split("_"))


# meiva:note
# The values this file installs for the credentials it decides about, one entry per name it
# writes rather than pops. Two readers share the map: the env block below assigns from it, and
# the snapshot underneath it leaves its own sentinels out. That second reader is what makes the
# check true under `xdist`: a worker is a child of a controller whose import of this file
# already cleaned the environment, so what the worker inherits is this suite's sentinel - the
# state the run is meant to have, not a launcher's secret. Reading it as one reddened the
# sharded CI run of #5532 while the same test passed serially.
SENTINELS: Mapping[str, str] = {
    "MEIVA_CLUSTER_SECRET": "test-cluster-secret",
    "MEIVA_RUNNER_DB_PASSWORD": "test-runner-db-password",
}


# meiva:note
# Sixteen hex characters tell two real tokens apart and recover neither. `sha256` of the
# empty string is what an absent or emptied name hashes to, so "replaced with nothing" and
# "replaced with a sentinel" both read as replaced.
def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


AMBIENT_CREDENTIAL_DIGESTS: Mapping[str, str] = {
    name: _digest(value)
    for name, value in os.environ.items()
    if value and is_credential_name(name) and value != SENTINELS.get(name)
}


# meiva:note
# The credential names still holding the value this process started with. Empty is the
# healthy answer on every machine: the block below replaces each name it knows, and a name
# it does not know is the leak to name out loud rather than to inherit.
def survived_credential_names() -> list[str]:
    return sorted(
        name
        for name, digest in AMBIENT_CREDENTIAL_DIGESTS.items()
        if _digest(os.environ.get(name, "")) == digest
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
# meiva:link tests/docs/test-fixtures/history-dump-isolation.md
os.environ["MEIVA_COMPACT_HISTORY_DUMP"] = "false"

# meiva:note
# The suite is profile-less, like CI.
#
# A local run launched from a fleet agent / runner process inherits the launcher's
# MEIVA_PROCESS_PROFILE marker; the pytest process has no process kind, so pop it
# here before any project import so local runs match CI.
os.environ.pop("MEIVA_PROCESS_PROFILE", None)
# meiva:note
# The suite owns its identities. Inheriting a native id would attach SDK reads to the
# launcher rather than the test's isolated home. A test that needs launch markers supplies its own after this
# bootstrap.
os.environ.pop("MEIVA_AGENT_ID", None)

# meiva:note
# Credentials the launching process carries do not reach the suite. Two ways one arrives
# here and never arrives in CI: the login shell exports the operator's real ~/.meiva/.env
# into every child process (the 2026-08-04 shell-env leak class), and a launcher hands the process it starts its own machine token. Either way a
# test that reads one asserts a different world depending on where it ran — green in CI, red
# on one box, for a reason no diff explains.
#
# `MEIVA_API_TOKEN` is popped, never pinned and never replaced by a sentinel: absent is the
# state CI runs in, and a test that needs a token sets it itself.
os.environ.pop("MEIVA_API_TOKEN", None)
# meiva:note
# Host credentials, including a retired channel's secret, are still scrubbed: removal of a
# config field does not erase variables inherited from an older installation.
os.environ.pop("MEIVA_CF_API_TOKEN", None)
os.environ.pop("MEIVA_FEISHU_APP_SECRET", None)
os.environ.pop("MEIVA_TELEGRAM_BOT_TOKEN", None)
os.environ.pop("MEIVA_ALERTS_WEBHOOK_TOKEN", None)
# meiva:note
# The runner database password is the one credential the suite's own home declares below: the
# environment side says the same thing, so a `derive_env` refresh reproduces the sentinel
# instead of the password the launching process carried.
os.environ["MEIVA_RUNNER_DB_PASSWORD"] = SENTINELS["MEIVA_RUNNER_DB_PASSWORD"]

# meiva:note
# The retired delivered-login marker an older launcher set: absent is the state CI runs in.
os.environ.pop("MEIVA_DB_GENERATION", None)

# The cluster secret authenticates bootstrap / /ops. Data-plane credentials
# are independent, including in the private test bootstrap. Use a URL-safe token that
# passes the cluster_secret validator. Individual auth tests monkeypatch it (incl.
# to "" for the unset-fail-closed paths).
os.environ["MEIVA_CLUSTER_SECRET"] = SENTINELS["MEIVA_CLUSTER_SECRET"]
# The suite's secret-bearing servers include the e2e ops daemon, which binds
# non-loopback. The deployment precondition requires a declared mode; overlay
# records the suite's private-network posture.
os.environ["MEIVA_TRANSPORT_ENCRYPTION"] = "overlay"

os.environ["MEIVA_MACHINE_HOST"] = "localhost"
# The session unit's identity: spawn_agent / claim_agent_row read machine_name(), and a runner
# flag with a gateway URL is a configured agent-runner. Subprocess tests inherit it.
os.environ["MEIVA_MACHINE_NAME"] = f"test-{_SESSION_SUFFIX}"
os.environ["MEIVA_MACHINE_SERVE_AGENT_RUNNER"] = "true"

# The gateway address every client-side caller resolves. Pinned unconditionally,
# like the db/redis/secret sentinels above, so the suite resolves the same fake
# gateway everywhere instead of inheriting whatever the box happens to be enrolled
# with.
os.environ["MEIVA_GATEWAY_URL"] = "http://test-gateway.invalid:8000"
# meiva:note
# Shell-session and execution transport tests have no inherited desktop-helper route.
# This switch does not disable mandatory macOS application-root ancestry:
# The root permissions-helper guard forbids those native effects separately.
# A shell-session transport test can deliberately patch its own helper capability.
os.environ["MEIVA_PERMISSIONS_HELPER_SPAWN"] = "false"
# meiva:note
# The spawn-attribution marker rides a second channel the pin above cannot
# close: the signed helper stamps MEIVA_PERMISSIONS_HELPER_PID (its own pid)
# into every direct child (services/desktop/permissions_helper/helper/main.swift),
# descendants inherit it, and ancestry checks
# treat a marked process whose ancestor chain lacks the helper as an
# orphaned child — the agent-host heartbeat then self-terminates with os._exit(70),
# killing an in-process test run (test_host_turn_progress_publish.py,
# 2026-09-12; 4 passed then rc=70). Popped, never set empty: an empty value
# is a MALFORMED marker, i.e. a broken chain. PORT (which helper instance)
# is stripped with it so the suite carries no helper spawn context at all —
# the state CI runs in. A test that needs the marker sets it via monkeypatch
# (tests/harness/test_helperproc.py).
os.environ.pop("MEIVA_PERMISSIONS_HELPER_PID", None)
os.environ.pop("MEIVA_PERMISSIONS_HELPER_PORT", None)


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
    against the operator's real home again.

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
            "suite to the operator's real ~/.meiva, production credentials included. Move the import below this assertion, or "
            "list the plugin that imports it after tests.fixtures.env_bootstrap in the "
            "repo-root conftest.py."
        )


_assert_env_precedes_project_imports()

# These owners are settings-free: isolate ports before a subject chooses to boot config.
from base.host.env import port_lease
from base.host.env.port_table import FIXED_PORTS
from base.host.env.registry import health_port_env_aliases
from base.native_process.os_platform import raise_fd_limit

os.environ["MEIVA_EXEC_TIMEOUT_SECONDS"] = "60.0"


# meiva:note
# `count` different localhost ports that stay this session's for its whole life.
#
# The lease (`base.host.env.port_lease`) is the host-wide authority, not this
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


_HEALTH_PORT_FIELDS = tuple(
    alias.removeprefix("MEIVA_").lower() for alias in health_port_env_aliases().values()
)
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
# The session backends (posixproc / PTY supervisor) spawn detached children from
# this process; the fd raise guarantees the launch cannot fail on a low fd limit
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
def session_ports() -> dict[str, int]:
    """One kernel-assigned port per slot of the fixed table, for test homes.

    A fixture for the same reason as `pristine_env`: it travels through pytest's
    own channel instead of a module path that depends on how the plugin loads.
    """
    return dict(_SESSION_PORTS)
