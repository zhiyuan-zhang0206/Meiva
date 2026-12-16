# meiva:note
# Native fixture cleanup covers every public per-test table, uses a private home and test-only URLs, and keeps the full-run selection guard active.
# meiva:link tests/fixtures/docs/native-provisioning.md
from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.native_process.loaded_commit import LoadedCommit
from tests._os_jobs import host_meiva_os_jobs
from tests.fixtures.env_bootstrap import (
    TEST_MEIVA_HOME,
)
from tests.fixtures.loaded_modules import loaded_attribute

_OS_JOBS_AT_START = host_meiva_os_jobs()
_PROCESS_IMAGE_KEY = pytest.StashKey[LoadedCommit]()


# meiva:link tests/docs/test-fixtures/catalog-boot.md
@pytest.fixture(scope="session", autouse=True)
def _catalog_cluster_projection() -> Iterator[None]:
    """Deliver real plugin policy for this test worker's catalog consumers.

    Session environment belongs to the provisioning owner. Collections that import
    neither configuration nor a model catalog keep their settings-free boot.
    """
    config = sys.modules.get("base.config")
    if config is None and "base.packages.plugin_providers" not in sys.modules:
        yield
        return
    if config is None:
        from base import config
    config.ensure_eager()
    from base.host.env.registry import PLUGIN_CLUSTER_CONFIG_ENV
    from base.packages.plugins.config_registration import plugin_bootstrap_config

    previous = os.environ.get(PLUGIN_CLUSTER_CONFIG_ENV)
    os.environ[PLUGIN_CLUSTER_CONFIG_ENV] = plugin_bootstrap_config(home=TEST_MEIVA_HOME)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(PLUGIN_CLUSTER_CONFIG_ENV, None)
        else:
            os.environ[PLUGIN_CLUSTER_CONFIG_ENV] = previous


_VALUE_OPTIONS = frozenset(
    {
        "--ignore",
        "--deselect",
        "--ignore-glob",
        "--rootdir",
        "--basetemp",
        "--confcutdir",
        "--cov",
        "--junitxml",
    }
)


def full_run_guard_message(
    rootpath: Path, args: list[str], env: Mapping[str, str], cwd: Path, *, home: Path
) -> str | None:
    if env.get("GITHUB_ACTIONS") == "true":
        return None
    if env.get("MEIVA_ALLOW_FULL_PYTEST") == "1":
        return None

    shared_roots = {
        (home / "Meiva").resolve(),
        (home / ".meiva" / "source").resolve(),
    }
    resolved_rootpath = rootpath.resolve()
    if resolved_rootpath not in shared_roots:
        return None

    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in _VALUE_OPTIONS:
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        selected_path = Path(arg.split("::", maxsplit=1)[0])

        if selected_path.is_absolute():
            candidates = [selected_path]
        else:
            candidates = [cwd / selected_path, resolved_rootpath / selected_path]
        if any(candidate.is_file() for candidate in candidates):
            return None

    return """\
Full local pytest runs are blocked on this shared Meiva checkout.
User ruling (2026-08-24): do not run the full suite on the shared production host.
Run a targeted test instead:
  pytest tests/<path>::<func>
Directory-only selections are blocked because they still collect too much.
Full-suite verification runs in GitHub CI when you push.
For an explicitly user-approved local full run, use:
  MEIVA_ALLOW_FULL_PYTEST=1 pytest ...
Do not use this override without user approval."""


def pytest_configure(config: pytest.Config) -> None:
    message = full_run_guard_message(
        config.rootpath, config.args, os.environ, config.invocation_params.dir, home=Path.home()
    )
    if message is not None:
        pytest.exit(message, returncode=1)
    if _PROCESS_IMAGE_KEY not in config.stash:
        config.stash[_PROCESS_IMAGE_KEY] = LoadedCommit.capture(Path(__file__).resolve().parents[2])


# meiva:note
# Quiesce the telemetry this process has already loaded: drain the emitter. A process that never
# imported telemetry has nothing running to quiesce, and importing it here would put the whole
# telemetry package into every test's dependency set (the rule `_telemetry_drained` in
# `guards.py` follows too).
def quiesce_loaded_telemetry() -> None:
    sync = loaded_attribute("base.telemetry.emitter", "sync")
    if sync is not None:
        sync()


def _fail_on_leaked_os_jobs(session: pytest.Session) -> None:
    leaked = sorted(host_meiva_os_jobs() - _OS_JOBS_AT_START)
    if not leaked:
        return
    sys.stderr.write(
        "\nOS-SCHEDULER LEAK: this pytest run registered or rewrote "
        f"{len(leaked)} job(s) on the host:\n  "
        + "\n  ".join(leaked)
        + "\nThe suite runs with MEIVA_OS_JOBS_ENABLED=false (see "
        "the explicit registrar enabled argument), only the default home may register "
        "a job (base.host.system.cron.mechanics.owns_os_job_home), and the helper native-effect "
        "guard is on. A job listed here means a test bypassed one of these "
        "boundaries. The job was left in place: it replaced the host's own, so "
        "re-run `meiva converge` to restore it, unless this was your own `meiva start`.\n",
    )
    session.exitstatus = 1


_PEAK_MEMORY_CEILING_MB = 6144


def _peak_memory_mb() -> tuple[float, str]:
    import resource

    from base.host.proc import run_bounded

    if sys.platform == "darwin":
        out = run_bounded(
            ["/usr/bin/footprint", "-p", str(os.getpid())],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        units = {"B": 1e-6, "KB": 1e-3, "MB": 1.0, "GB": 1e3, "TB": 1e6}
        match = re.search(r"phys_footprint_peak:\s+([\d.]+)\s*(B|KB|MB|GB|TB)", out)
        if match:
            return float(match.group(1)) * units[match.group(2)], "phys_footprint_peak"

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6, "ru_maxrss"
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e3, "ru_maxrss"


def _fail_on_runaway_memory(session: pytest.Session) -> None:
    peak_mb, gauge = _peak_memory_mb()
    if peak_mb <= _PEAK_MEMORY_CEILING_MB:
        return
    sys.stderr.write(
        f"\nMEMORY CEILING: this pytest worker peaked at {peak_mb / 1024:.1f} GiB "
        f"({gauge}), over the {_PEAK_MEMORY_CEILING_MB / 1024:.0f} GiB ceiling in "
        "tests/fixtures/provisioning.py. A test suite does not need that much memory, so this is "
        "a runaway rather than a big test: look for a product retry loop bounded by "
        "wall clock whose sleep a test replaced with a no-op (issue #1001), or a "
        "recorder list a stubbed call appends to without bound. Profile with "
        "`footprint -p <pid>` per test rather than ps RSS, which under-reports on "
        "macOS by roughly 10x.\n",
    )
    session.exitstatus = 1


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    import shutil

    _fail_on_leaked_os_jobs(session)
    _fail_on_runaway_memory(session)
    shutil.rmtree(TEST_MEIVA_HOME, ignore_errors=True)


@pytest.fixture
def event_bus():
    from base.events.live.bus import EventBus

    return EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS)
