"""The root leak guard locates every first-party module, and waits for one still being imported.

`tests/ci/test_leak_guard.py` locks what the guard names; this file locks which modules it watches.
"""

from __future__ import annotations

import importlib.machinery
import os
import re
import sys
import types
from pathlib import Path

import pytest

from tests.fixtures import leak_guard

_FAKE_MODULES = 400


class _ImportingSpec(importlib.machinery.ModuleSpec):
    """`ModuleSpec` as the import system leaves it: `_initializing` is set while a body runs."""

    _initializing: bool = False


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    return tmp_path / "repo"


@pytest.fixture
def modules(repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> list[types.ModuleType]:
    """Stand-in first-party modules registered in `sys.modules`, next to the real thousands."""
    made: list[types.ModuleType] = []
    for i in range(_FAKE_MODULES):
        module = types.ModuleType(f"leak_cost_fake_{i}")
        module.__file__ = str(repo_root / "pkg" / f"m{i}.py")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        made.append(module)
    return made


@pytest.fixture
def run(repo_root: Path, modules: list[types.ModuleType]) -> leak_guard.Run:
    del modules  # registered before the guard looks
    guard = leak_guard.Run()
    guard.configure(str(repo_root))
    return guard


# -- locating modules ----------------------------------------------------------------------------


def test_a_module_another_thread_is_still_importing_is_watched_once_it_is_done(
    run: leak_guard.Run, repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A background thread's lazy import registers the module before its body ran. The names the body
    then defines are that import's, not a leak of the test that happens to be running."""
    spec = _ImportingSpec("leak_cost_fake_importing", None)
    spec._initializing = True  # what the import system sets until the body is done
    importing = types.ModuleType(spec.name)
    importing.__spec__ = spec
    importing.__file__ = str(repo_root / "pkg" / "importing.py")
    monkeypatch.setitem(sys.modules, importing.__name__, importing)

    before = run.capture()
    assert run.watch.tracked == _FAKE_MODULES  # half built: not watched yet
    importing.__dict__.update(defined_by_the_body=1)
    spec._initializing = False
    assert run.compare(before) == []
    assert run.watch.tracked == _FAKE_MODULES + 1  # done: watched from here on

    before = run.capture()
    importing.__dict__["added_by_a_test"] = 1
    assert [kind for kind, _ in run.compare(before)] == ["module-attr"]


# -- what counts as first-party: the same rule as before ------------------------------------------

ROOT = "/work/repo/"
_EXCLUDED_DIRS = re.compile(r"(?:^|[\\/])(?:tests|site-packages|node_modules)[\\/]")


def _the_rule(file: str, root: str = ROOT) -> bool:
    """The rule the guard applied one module at a time before it located modules in bulk, verbatim."""
    if not file.startswith(root):
        return False
    relative = file[len(root) :]
    return not (relative.startswith(".") or _EXCLUDED_DIRS.search(relative))


def test_every_first_party_module_of_this_process_is_located(
    request: pytest.FixtureRequest,
) -> None:
    """The guard skips the submodules of an installed top-level module unread; none may be ours.

    The per-module rule over everything this process has imported is the oracle. This is the check
    that the import system's rule (a package keeps its submodules below its own directory) holds
    for the real repository: a first-party file loaded under an installed package's name fails here.
    """
    root = str(request.config.rootpath).rstrip(os.sep) + os.sep  # the root the guard itself uses
    watch = leak_guard.ModuleWatch(leak_guard.first_party_pattern(root).match)
    watch.sync()
    expected = {
        name
        for name, module in list(sys.modules.items())
        if isinstance(module, types.ModuleType)
        and isinstance(file := vars(module).get("__file__"), str)
        and _the_rule(file, root)
    }
    assert len(expected) > 100  # the repository's own modules are imported by the root plugins
    located = set(watch._names)
    assert sorted(expected - located) == [], "first-party modules the guard does not watch"
    assert sorted(located - expected) == [], "modules the guard watches that the rule rejects"
