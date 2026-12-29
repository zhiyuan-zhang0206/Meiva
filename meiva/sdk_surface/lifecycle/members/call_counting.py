"""Per-call SDK call counting.

Every public ``meiva.*`` callable is wrapped, once, by a transparent recorder installed by
the SDK installation (``meiva.sdk_surface.lifecycle.install``) over the final surface — after the plugin
load, outermost of any plugin wrap layer. The recorder counts each public entry, including one
whose body raises, in the tally of the execution it was admitted under.

Transparency contract — the recorder MUST NOT perturb the SDK surface:
  - ``functools.wraps(original)`` copies name / qualname / module / doc / ``__dict__``
    and sets ``__wrapped__``, so ``inspect.signature`` (and therefore ``meiva.help``)
    resolves the original signature byte-for-byte, and function-attached members
    (``meiva.understand.UnderstandError``) survive via the ``__dict__`` copy.
  - Return values, exceptions and cancellation pass through unchanged.

Nested public entries count independently. The process-local execution context
holds an optional tally; a process without one counts nothing.
Static functions are wrapped by the installation; dynamic
MCP calls are wrapped at their common call funnel.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from types import ModuleType
from typing import TypeGuard, assert_never

from base.host.boundary.untyped import object_of
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.tally import SdkCallTally
from meiva.sdk_surface.introspection.discovery import agent_visible_names
from meiva.sdk_surface.lifecycle.members.plans.recorder_plan import (
    RECORDER_MARK,
    is_recorder,
    restore_target,
)
from meiva.sdk_surface.lifecycle.members.plans.surface_plan import (
    MemberKind,
    mcp_call_name,
    member_kind,
)


def _recorder[F: Callable[..., object]](fn: F) -> F:
    setattr(fn, RECORDER_MARK, fn)
    return fn


# meiva:note
# The tally is read when the call is admitted, so changing context during the call cannot move
# the count to another execution.
def _tally() -> SdkCallTally | None:
    bound = process_context.ambient_context()
    return None if bound is None else bound.sdk_calls


def make_recorder(
    original: Callable[..., object],
    fq: str,
) -> Callable[..., object]:
    """Transparent proxy around ``original`` that counts the call as ``fq``."""

    @functools.wraps(original)
    def recorder(*args: object, **kwargs: object) -> object:
        tally = _tally()
        try:
            return original(*args, **kwargs)
        finally:
            if tally is not None:
                tally.add(fq)

    if _coroutine_callable(original):

        @functools.wraps(original)
        async def async_recorder(*args: object, **kwargs: object) -> object:
            tally = _tally()
            try:
                return await original(*args, **kwargs)
            finally:
                if tally is not None:
                    tally.add(fq)

        return _recorder(async_recorder)

    return _recorder(recorder)


# meiva:note
# The callable its own `async def` returned, which is the check that picks which recorder to
# build.
def _coroutine_callable(
    fn: Callable[..., object],
) -> TypeGuard[Callable[..., Coroutine[object, object, object]]]:
    return inspect.iscoroutinefunction(fn)


# meiva.mcps exposes its tools dynamically (the servers come from configuration), so the namespace
# walk cannot reach them. Every MCP tool call - text form `meiva.mcps.<server>.<tool>(...)` and the
# `raw` form - funnels through `meiva.mcps.call_funnel.call_raw(source, server, tool, ...)`, so one
# wrapper there counts them all, keyed by the runtime server + tool. `meiva.mcps.call_funnel` is
# the module that holds it.
_MCP_CALL_FUNNEL = "call_raw"


def make_mcp_recorder(
    original: Callable[..., object],
) -> Callable[..., object]:
    """Recorder for the MCP call funnel — derives the fq from the runtime args."""

    @functools.wraps(original)
    def recorder(source: object, server: str, tool: str, *args: object, **kwargs: object) -> object:
        tally = _tally()
        try:
            return original(source, server, tool, *args, **kwargs)
        finally:
            if tally is not None:
                tally.add(mcp_call_name(server, tool))

    return _recorder(recorder)


# meiva:note
# Walk the namespace tree under `root` → ``(parent, attr, fq)`` for every public callable.
#
# ``fq`` is the dotted path under ``meiva`` (``files.read``, ``shell.sessions.new``,
# ``understand``) — the key space the tally reports. Recurses into sub-namespaces (modules /
# SimpleNamespace); targets routines; skips classes, constants, and dynamic namespaces served by
# ``__getattr__``.
def _instrument_targets(root: object) -> list[tuple[object, str, str]]:
    targets: list[tuple[object, str, str]] = []
    seen: set[int] = set()

    def walk(container: object, prefix: str) -> None:
        if id(container) in seen:
            return
        seen.add(id(container))
        # meiva:note
        # agent_visible_names is the single source of truth for the agent surface (help / SDK-
        # expand / doc-lint share it), and raises for a container that declares none. A surface
        # computed by a property (meiva.skills, an MCP server) names members served by
        # `__getattr__`, which the static read below never finds, so it is not computed: installing
        # the SDK scans no skills and reaches no MCP server.
        for name in agent_visible_names(container, resolve_properties=False):
            # meiva:note
            # getattr_static, never getattr: a dynamically-served member (e.g.
            # meiva.self.MACHINE_SPEC, computed via module __getattr__) must not be force-
            # evaluated — it can raise (MachineNameMissing when unset) and crash install() ->
            # load_extensions. Statically-resolvable functions and submodules (the only things
            # we wrap / recurse) are all real attributes.
            attr = object_of(inspect.getattr_static, container, name, None)
            if attr is None:
                continue
            fq = f"{prefix}{name}"
            kind = member_kind(attr)
            match kind:
                case MemberKind.ROUTINE:
                    targets.append((container, name, fq))
                case MemberKind.NAMESPACE:
                    walk(attr, f"{fq}.")
                case MemberKind.OTHER:
                    continue
                case _:
                    assert_never(kind)

    walk(root, "")
    return targets


# meiva:note
# What an installation counts: every public routine under the `meiva` module (the walk) and the
# module that holds the MCP call funnel, whose dynamic tool calls the walk cannot reach. Read once
# from the module the installer writes; `install` takes the value, so a test counts over a namespace
# it builds.
@dataclass(frozen=True)
class CountedSurface:
    routines: tuple[tuple[object, str, str], ...]
    funnel_module: object | None


def read_surface(root: ModuleType) -> CountedSurface:
    mcps = object_of(inspect.getattr_static, root, "mcps", None)
    funnel_module = object_of(inspect.getattr_static, mcps, "call_funnel", None)
    return CountedSurface(
        routines=tuple(_instrument_targets(root)),
        funnel_module=funnel_module,
    )


# meiva:note
# A member the walk enumerated but the namespace no longer carries (`MEIVA_SDK_DISABLE` deletes the
# global). Distinct from a member that is still there and stopped being callable, which raises.
_MISSING = object()


# meiva:note
# Wrap every public ``meiva.*`` callable of `surface` with the recording proxy. Idempotent.
#
# Called by ``meiva.sdk_surface.lifecycle.install`` after plugins load, so plugin namespaces / members /
# declared wrap layers are all present and get counted too (the recorder sits outermost of any
# plugin wrap). Re-running only wraps targets whose current top callable is not already a
# recorder, so it is safe to call on every plugin reload — a newly plugin-wrapped target gets a
# fresh outermost recorder.
#
# Returns the restore ledger: the ``(parent, attr)`` pairs this call actually wrapped, in wrap
# order. The installation carries it; ``uninstall(ledger)`` restores from it.
def install(*, surface: CountedSurface) -> tuple[tuple[object, str], ...]:
    funnel_mod = surface.funnel_module
    funnel = None if funnel_mod is None else object_of(getattr, funnel_mod, _MCP_CALL_FUNNEL, None)
    wrapped: list[tuple[object, str]] = []
    for parent, attr, fq in surface.routines:
        current = object_of(getattr, parent, attr, _MISSING)
        if current is _MISSING or is_recorder(current):
            continue
        if not callable(current):
            raise TypeError(
                f"meiva.{fq} is no longer callable ({type(current).__name__}); "
                "the surface changed since install() enumerated it"
            )
        setattr(parent, attr, make_recorder(current, fq))
        wrapped.append((parent, attr))

    if funnel_mod is not None and callable(funnel) and not is_recorder(funnel):
        setattr(funnel_mod, _MCP_CALL_FUNNEL, make_mcp_recorder(funnel))
        wrapped.append((funnel_mod, _MCP_CALL_FUNNEL))
    return tuple(wrapped)


def uninstall(ledger: tuple[tuple[object, str], ...]) -> None:
    """Restore every counted target in `ledger` to the callable the recorder wraps — test
    teardown, so a test that installs the recorders does not leak them into the
    shared ``meiva`` singleton the rest of the suite imports.

    ``ledger`` is the record ``install()`` returned — the ``(parent, attr)`` pairs it
    actually wrapped, in wrap order; the Installation carries it
    (``installation.installed().counted``), and the consumer-local SDK restore
    (``meiva/tests/fixtures/sdk.py``) passes that ledger. Direct callers own their
    returned ledger and restore it in their own ``finally``.

    Restore from the record, never by re-walking the namespace: the walk resolves
    dynamic member surfaces (``meiva.skills``'s index scans the skills tree and reads
    the install registry) and must not run at teardown, where a test's
    deliberately-broken state can make it raise — teardowns then
    explode after the test bodies have gone green.
    """
    # O(1) early-out: the ledger is empty when nothing was wrapped. Without it every
    # per-test teardown would pay for a full restore pass that could only find nothing.
    if not ledger:
        return
    for parent, attr in ledger:
        original = restore_target(getattr(parent, attr, None))
        if original is not None:
            setattr(parent, attr, original)
