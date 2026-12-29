# meiva:note
# Unit tests for meiva/sdk_surface/lifecycle/members/call_counting.py — the per-call SDK recorder.
#
# The recorder wraps every public `meiva.*` callable to count each public entry in the execution's
# tally. These tests pin the two things that make it safe to bolt onto the whole SDK surface: it
# is byte-for-byte transparent to `meiva.help` / signatures, and records each entry independently.


from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import os
from collections.abc import Coroutine, Generator, Iterator
from dataclasses import replace
from types import ModuleType, SimpleNamespace
from typing import TypeGuard

import pytest

import meiva
from base.api_contracts.runtime.machine_identity import MachineFacts
from base.host.boundary.untyped import object_of
from base.paths import meiva_home
from meiva.sdk_surface import meiva_module
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.clients import ClientSet
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.sdk_surface.context.process.model.tally import SdkCallTally
from meiva.sdk_surface.lifecycle.members import call_counting
from meiva.sdk_surface.lifecycle.members.plans.recorder_plan import is_recorder


@pytest.fixture
def capture() -> Iterator[ClientSet]:
    """Bind a fresh context for the test, and put the previous one back."""
    clients = ClientSet()
    previous = process_context.unbind_context()
    process_context.bind_context(
        MeivaContext(clients=clients, meiva_home=meiva_home(), environ=os.environ)
    )
    try:
        yield clients
    finally:
        process_context.unbind_context()
        if previous is not None:
            process_context.bind_context(previous)


@contextlib.contextmanager
def _execution_tally() -> Generator[SdkCallTally, None, None]:
    """A test execution explicitly owns its SDK tally through the local context."""
    previous = meiva.context
    tally = SdkCallTally()
    process_context.bind_context(replace(previous, sdk_calls=tally))
    try:
        yield tally
    finally:
        process_context.bind_context(previous)


# meiva:note
# A recorder answers `object` (the surface it wraps is arbitrary), and the awaited-call test drives
# the coroutine its wrapped `async def` returns; the value is narrowed here, not asserted away.
def _coroutine(value: object) -> TypeGuard[Coroutine[object, object, object]]:
    return inspect.iscoroutine(value)


def _install_recorders(root: ModuleType | None = None) -> tuple[tuple[object, str], ...]:
    surface = call_counting.read_surface(root if root is not None else meiva_module())
    return call_counting.install(surface=surface)


def _help(*targets: object) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        meiva.help(*targets)
    return buf.getvalue()


@pytest.fixture
def _installed() -> Iterator[None]:
    """Install the recorders over the real `meiva` singleton, then restore — so a
    wrapped function never leaks into the rest of the suite."""
    ledger = _install_recorders()
    try:
        yield
    finally:
        call_counting.uninstall(ledger)


# ── transparency ──────────────────────────────────────────────────────────────


def test_help_is_byte_identical_across_install() -> None:
    """Acceptance for the transparency contract: call counting must not change a single
    byte of what the agent sees via `meiva.help`."""
    before_root = _help(meiva)
    before_ns = _help(meiva.files)
    before_fn = _help(meiva.files.read)

    ledger = _install_recorders()
    try:
        assert _help(meiva) == before_root
        assert _help(meiva.files) == before_ns
        assert _help(meiva.files.read) == before_fn
    finally:
        call_counting.uninstall(ledger)


def test_install_is_idempotent(_installed: None) -> None:
    once = meiva.files.read
    _install_recorders()  # second install must not double-wrap
    assert meiva.files.read is once


# ── enumeration ───────────────────────────────────────────────────────────────


def test_instrument_targets_does_not_evaluate_raising_dynamic_member() -> None:
    """Regression: meiva.self.MACHINE_SPEC is served via module
    __getattr__ that computes machine identity and raises MachineNameMissing when unset
    (CI / isolated $MEIVA_HOME / schedule runner). The walk resolves members statically, so
    it never force-evaluates them — otherwise install() crashes load_extensions in the
    child (rc=1)."""
    import base.api_contracts.runtime.machine_identity

    host_identity = MachineFacts.of(name="", host="", description=None)
    prior = process_context.unbind_context()
    process_context.bind_context(
        MeivaContext(host_identity=host_identity, meiva_home=meiva_home(), environ=os.environ)
    )
    try:
        # sanity: normal attribute access really does raise under this condition
        with pytest.raises(base.api_contracts.runtime.machine_identity.MachineNameMissing):
            _ = meiva.self.MACHINE_SPEC

        fqs = {fq for _parent, _attr, fq in call_counting.read_surface(meiva_module()).routines}
        assert "self.compact" in fqs  # real functions still enumerated
        assert "self.MACHINE_SPEC" not in fqs  # dynamic constant skipped, not evaluated
    finally:
        process_context.unbind_context()
        if prior is not None:
            process_context.bind_context(prior)


def test_instrument_targets_does_not_evaluate_a_dynamic_namespace_directory() -> None:
    class Dynamic(ModuleType):
        def __dir__(self) -> list[str]:
            pytest.fail("instrumentation must not load skills or discover remote MCP servers")

    def inner() -> str:
        return "inner"

    def top() -> str:
        return "top"

    dynamic = Dynamic("probe_root.dynamic")
    dynamic.__dict__.update(inner=inner, __all_for_meiva__=["inner"])
    root = ModuleType("probe_root")
    root.__dict__.update(top=top, dynamic=dynamic, __all_for_meiva__=["top", "dynamic"])

    assert {fq for _parent, _attr, fq in call_counting.read_surface(root).routines} == {
        "top",
        "dynamic.inner",
    }


# ── recorder wrapping ────────────────────────────────────────────────────────


def test_mcp_recorder_derives_fq_from_runtime_args(capture: ClientSet) -> None:
    """MCP tools are dynamic, so the funnel recorder builds the fq from server/tool at
    call time."""

    def _fake_call(source: object, server: str, tool: str, **_kw: object) -> dict[str, str]:
        return {"server": server, "tool": tool}

    rec = call_counting.make_mcp_recorder(_fake_call)
    with _execution_tally() as tally:
        assert rec(None, "chrome", "navigate", url="x") == {"server": "chrome", "tool": "navigate"}
    assert tally.snapshot() == {"mcps.chrome.navigate": 1}


def test_install_wraps_and_restores_the_mcp_call_funnel() -> None:
    """install()/uninstall() wrap the meiva.mcps.call_funnel.call_raw funnel, which the namespace
    walk cannot reach, and restore it."""
    import meiva.mcps

    before = meiva.mcps.call_funnel.call_raw
    ledger = _install_recorders()
    try:
        assert meiva.mcps.call_funnel.call_raw is not before
        assert is_recorder(meiva.mcps.call_funnel.call_raw)
    finally:
        call_counting.uninstall(ledger)
    assert meiva.mcps.call_funnel.call_raw is before


# meiva:note
# Teardown restores from the install() ledger, not a fresh namespace walk — the walk
# re-resolves dynamic member surfaces (the `meiva.skills` index scans the skills tree and reads
# the install registry), which state a passing test arranged can poison after the test itself
# went green. The surface is a value `install` takes, and `uninstall` receives only the ledger
# it returned.
def test_uninstall_restores_from_the_install_record_without_a_namespace_walk() -> None:

    def demo() -> str:
        return "ok"

    target = SimpleNamespace(demo=demo)
    surface = call_counting.CountedSurface(routines=((target, "demo", "demo"),), funnel_module=None)
    ledger = call_counting.install(surface=surface)
    try:
        current = object_of(getattr, target, "demo")
        assert current is not demo
        assert callable(current) and is_recorder(current)
    finally:
        call_counting.uninstall(ledger)
    assert object_of(getattr, target, "demo") is demo


async def test_a_call_that_raises_still_counts(capture: ClientSet) -> None:
    def body() -> None:
        raise asyncio.CancelledError("boom")

    async def async_body() -> None:
        body()

    sync = call_counting.make_recorder(body, "probe.sync")
    pending = call_counting.make_recorder(async_body, "probe.async")
    with _execution_tally() as tally:
        with pytest.raises(asyncio.CancelledError):
            sync()
        awaitable = pending()
        assert _coroutine(awaitable)
        with pytest.raises(asyncio.CancelledError):
            await awaitable
    assert tally.snapshot() == {"probe.sync": 1, "probe.async": 1}


async def test_an_awaited_call_counts_in_the_tally_it_was_admitted_under(
    capture: ClientSet,
) -> None:
    """A later context change cannot move an already-admitted async SDK call."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def held() -> None:
        entered.set()
        await release.wait()

    with _execution_tally() as first_tally:
        pending = call_counting.make_recorder(held, "probe.held")()
        assert _coroutine(pending)
        first = asyncio.create_task(pending)
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            with _execution_tally() as second_tally:
                call_counting.make_recorder(lambda: None, "probe.next")()
                release.set()
                await first
        finally:
            release.set()
            await first
    assert first_tally.snapshot() == {"probe.held": 1}
    assert second_tally.snapshot() == {"probe.next": 1}
