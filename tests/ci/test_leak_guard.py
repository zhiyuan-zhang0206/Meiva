"""The root leak guard (`tests/fixtures/leak_guard.py`): it names the test that leaks, and nothing else.

A synthetic suite (`leak_guard_suite.py`) goes through real pytest in a scratch rootdir and the
guard is asserted from its observable outputs: it reds a leaker, stays silent on the clean idioms,
and `fail` is its default mode.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.ci.tests import leak_guard_suite

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GUARD = "tests.fixtures.leak_guard"
_RESTORE = "tests.fixtures.identity_restore"
# The plugins of the repo-root conftest that matter here, in its order.
_ROOT_STACK = (_GUARD, _RESTORE)
_TESTS = "leakdemo/tests"

LEAKERS = {
    "test_leaker_setattr_getattr_served_name": "module-attr",
    "test_leaker_delenv_raising_false": "env",
    "test_leaker_install_namespace": "module-attr",
    "test_leaker_cwd": "cwd",
    "test_leaker_signal_handler": "signal",
    "test_leaker_clock_timezone": "timezone",
}
IDENTITY_VICTIM = "test_victim_stale_identity"
VICTIMS = {
    "test_victim_identity_read",
    "test_victim_expects_unset_port",
    "test_victim_plain_namespace_name",
    "test_victim_clock_is_not_the_leaked_zone",
    IDENTITY_VICTIM,
}


@dataclass(frozen=True)
class Run:
    code: int
    out: str
    junit: Path
    properties: dict[str, list[tuple[str, str]]]  # testcase name -> its (property, value) pairs
    outcomes: dict[str, str]  # testcase name -> passed | failed | error | skipped

    @property
    def named(self) -> dict[str, str]:
        """Test -> kind, for every LEAK / NOTE line of the guard's terminal section."""
        pattern = r"^\s+(?:LEAK|NOTE) \S+::(\S+) -- ([\w.\-]+):"
        return {m.group(1): m.group(2) for m in re.finditer(pattern, self.out, re.M)}

    def bad(self) -> set[str]:
        return {name for name, status in self.outcomes.items() if status in ("failed", "error")}


class Suite:
    """Real pytest runs over one synthetic suite, each run done once and remembered."""

    def __init__(self, root: Path) -> None:
        self.root = root
        leak_guard_suite.write_suite(root)
        self._runs: dict[tuple[object, ...], Run] = {}

    def run(
        self,
        *,
        mode: str | None = None,
        xdist: bool = False,
        plugins: tuple[str, ...] = (_GUARD,),
    ) -> Run:
        key = (mode, xdist, plugins)
        if key not in self._runs:
            self._runs[key] = _pytest(self.root, mode, xdist, len(self._runs), plugins=plugins)
        return self._runs[key]


def _child_env(mode: str | None) -> dict[str, str]:
    # The child must not inherit this run's pytest/coverage plumbing, nor an opinion about the guard.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            ("PYTEST_", "COV_CORE_", "COVERAGE_", "MEIVA_LEAK_GUARD", "GITHUB_ACTIONS")
        )
    }
    env["PYTHONPATH"] = str(
        _REPO_ROOT
    )  # the guard is a module of this repository, imported by name
    # Autoloading every installed pytest plugin costs ~1.8 s a run; the suite needs only these two.
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if mode is not None:
        env["MEIVA_LEAK_GUARD"] = mode
    return env


def _read_junit(junit: Path) -> tuple[dict[str, list[tuple[str, str]]], dict[str, str]]:
    """Per testcase name: its (property, value) pairs, and its outcome."""
    properties: dict[str, list[tuple[str, str]]] = {}
    outcomes: dict[str, str] = {}
    if not junit.exists():
        return properties, outcomes
    for case in ET.parse(junit).getroot().iter("testcase"):  # noqa: S314 - pytest's own report
        name = case.get("name") or ""
        props = case.findall("properties/property")
        if props:
            properties[name] = [(p.get("name") or "", p.get("value") or "") for p in props]
        status = {"error": "error", "failure": "failed", "skipped": "skipped"}
        outcomes[name] = next(
            (out for tag, out in status.items() if case.find(tag) is not None), "passed"
        )
    return properties, outcomes


def _pytest(
    root: Path,
    mode: str | None,
    xdist: bool,
    n: int,
    *,
    plugins: Sequence[str] = (_GUARD,),
) -> Run:
    junit = root / f"junit-{n}.xml"
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    for plugin in plugins:  # preloaded = registered before everything else, in this order
        command += ["-p", plugin]
    command += ["-p", "pytest_asyncio.plugin", "-c", "pytest.ini"]
    command += [f"--junitxml={junit}", "-o", "junit_family=xunit1"]
    command += ["-p", "xdist.plugin", "-n", "2"] if xdist else []
    done = subprocess.run(  # noqa: S603 - our own interpreter, a synthetic suite
        [*command, _TESTS],
        cwd=root,
        env=_child_env(mode),
        capture_output=True,
        text=True,
        check=False,
    )
    properties, outcomes = _read_junit(junit)
    return Run(done.returncode, done.stdout + done.stderr, junit, properties, outcomes)


@pytest.fixture(scope="module")
def suite(tmp_path_factory: pytest.TempPathFactory) -> Suite:
    return Suite(tmp_path_factory.mktemp("leak_suite"))


def test_fail_is_the_default(suite: Suite) -> None:
    default, fail = suite.run(), suite.run(mode="fail")  # MEIVA_LEAK_GUARD unset, and set to fail
    assert default.outcomes == fail.outcomes
    assert default.code == fail.code != 0
    assert "leak guard (fail):" in default.out


def test_the_clean_idioms_produce_no_finding(suite: Suite) -> None:
    run = suite.run()
    clean = {
        n for n in run.outcomes if not n.startswith(("test_leaker", "test_victim", "test_note"))
    }
    assert len(clean) >= 30
    assert not clean & (set(run.named) | set(run.properties))


@pytest.mark.parametrize(
    "xdist",
    [True],
)
def test_fail_mode_reds_only_the_leakers_at_their_own_teardown(suite: Suite, xdist: bool) -> None:
    run = suite.run(mode="fail", xdist=xdist, plugins=_ROOT_STACK)
    assert run.bad() == set(LEAKERS)
    assert {run.outcomes[name] for name in LEAKERS} == {"error"}
    assert not run.bad() & VICTIMS, "the state was put back before the victims ran"
    assert "leaked process-global state past its own teardown" in run.out
    assert "fix (env): monkeypatch.delenv(name, raising=False) records nothing" in run.out
