# meiva:note
# The CI failure this pins: a fixture looked a loaded module's attribute up with
# `sys.modules.get` and called it straight away, so a worker that was importing that
# module on another thread handed back the half-built module and the fixture died with
# "partially initialized module ... has no attribute". The race is not reproducible on
# demand, so the half-built state is installed directly: a module in `sys.modules`
# whose spec is still initializing. A module that finished importing and lost the
# attribute must stay an error — that is a rename or a deletion, not a race.
# meiva:link tests/fixtures/docs/native-provisioning.md
from __future__ import annotations

import importlib.machinery
import sys
import types

import pytest

from base.host.boundary.untyped import object_of
from tests.fixtures.loaded_modules import loaded_module

_IMPORTING = "base.log.process"
_SINK = "base.log.sink_under_test"


def _still_importing(name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    spec = importlib.machinery.ModuleSpec(name, loader=None)
    vars(spec)["_initializing"] = True
    module.__spec__ = spec
    return module


def test_a_module_still_importing_reads_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, _IMPORTING, _still_importing(_IMPORTING))

    assert loaded_module(_IMPORTING) is None


def test_an_attribute_lost_by_a_finished_module_stays_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finished = types.ModuleType(_SINK)
    monkeypatch.setitem(sys.modules, _SINK, finished)

    module = loaded_module(_SINK)
    assert module is not None
    assert module is finished
    with pytest.raises(AttributeError):
        _ = object_of(getattr, module, "close")


def test_loaded_module_answers_none_for_an_absent_module() -> None:
    assert loaded_module("no.such.module") is None
