"""`meiva.sdk_surface.install` — the one writer of the `meiva` module.

A process root names its SDK surface as values (`SdkSurface`: wraps and skill-root providers);
`install(surface)` applies every wrap in order and `uninstall()` takes all of it back. These tests
pin what only the whole install can promise: a round trip leaves `meiva` exactly as it found it, a
surface that cannot be applied is rolled back whole, the SDK-usage recorder sits outermost over the
wraps, and wrap layers stack in declaration order.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import meiva
from base.agents.context.clients import ClientSet
from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from meiva.sdk_surface import install, process_context, skill_sources, wraps
from meiva.sdk_surface.installation import NO_SURFACE, SdkSurface, SdkWrap, installed
from meiva.sdk_surface.pure.plans.metering.recorder_plan import is_recorder
from meiva.tests.fixtures.probe_namespace import add_probe_namespace


@pytest.fixture(autouse=True)
def _surface(emitted_events: EmittedEvents) -> Iterator[None]:
    """Start from no installation and bare callables, and leave no installation behind."""
    assert installed() is None
    prior = meiva.context
    clients = ClientSet(pipeline_factory=emitted_events.producer)
    process_context.bind_context(replace(prior, clients=clients))
    try:
        yield
    finally:
        try:
            install.uninstall()
        finally:
            try:
                clients.close()
            finally:
                process_context.bind_context(prior)


def _install(surface: SdkSurface = NO_SURFACE) -> None:
    sampling = fixed_sampling_owner()
    try:
        install.install(surface, sampling=sampling)
    except BaseException:
        sampling.close()
        raise


def _ping() -> str:
    """Return pong."""
    return "pong"


def _tag(name: str) -> Callable[..., Any]:
    """A wrapper that surrounds the inner result with `name(...)`."""

    def wrapper(inner: Callable[..., Any], *args: Any, **kwargs: Any) -> str:
        return f"{name}({inner(*args, **kwargs)})"

    return wrapper


def _passthrough(inner: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return inner(*args, **kwargs)


_CORE_DIR = Path(inspect.getfile(meiva)).resolve().parent


def _is_core_module(name: str) -> bool:
    """Whether a loaded module is backed by a file of the core `meiva` package."""
    file = getattr(sys.modules.get(name), "__file__", None)
    return file is not None and Path(file).resolve().is_relative_to(_CORE_DIR)


def _surface_snapshot() -> dict[str, Any]:
    """Everything an install may write that a test can observe from outside."""
    return {
        "all": list(meiva.__all_for_meiva__),
        "self_all": list(meiva.self.__all_for_meiva__),
        "files_read": meiva.files.read,
        "self_attrs": set(vars(meiva.self)),
        "wrappers": dict(wraps.wrappers()),
        "roots": skill_sources.roots(),
        "modules": {k for k in sys.modules if k.startswith("meiva.")},
    }


def _assert_surface_unchanged(before: dict[str, Any]) -> None:
    """The surface is what it was before the install.

    A core module that was imported for the first time since `before` (the first skill-root scan
    imports `meiva.skills.skill_index`, whichever test reaches it first on a worker) is a lazy import,
    not an install leftover.
    """
    after = _surface_snapshot()
    after["modules"] = {
        name for name in after["modules"] if name in before["modules"] or not _is_core_module(name)
    }
    assert after == before


def test_an_install_is_fully_removed_by_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _surface_snapshot()
    add_probe_namespace(monkeypatch, "install_ns", ping=_ping)
    root = tmp_path / "skills"
    root.mkdir()
    surface = SdkSurface(
        wraps=(
            SdkWrap("demo", "install_ns.ping", _tag("w")),
            SdkWrap("demo", "files.read", _passthrough),
        ),
        skill_sources=(lambda: [root],),
    )

    _install(surface)

    assert installed() is not None
    assert meiva.install_ns.ping() == "w(pong)"  # type: ignore[attr-defined]
    assert [p for p, _w in wraps.stack("install_ns.ping")] == ["demo"]
    assert [p for p, _w in wraps.stack("files.read")] == ["demo"]
    assert root in skill_sources.roots()

    install.uninstall()

    assert installed() is None
    assert wraps.wrappers() == {}
    monkeypatch.undo()
    _assert_surface_unchanged(before)


def test_uninstall_without_an_installation_is_a_no_op() -> None:
    before = _surface_snapshot()
    install.uninstall()
    assert installed() is None
    _assert_surface_unchanged(before)


def test_installing_twice_raises_until_uninstall() -> None:
    _install()

    with pytest.raises(RuntimeError, match="already installed"):
        _install()

    assert installed() is not None
    install.uninstall()
    _install()


def test_the_recorder_is_outermost_over_wraps_and_gone_after_uninstall(
    emitted_events: EmittedEvents, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_probe_namespace(monkeypatch, "install_ns", ping=_ping)
    original_read = meiva.files.read

    _install(
        SdkSurface(
            wraps=(
                SdkWrap("demo", "install_ns.ping", _tag("w")),
                SdkWrap("demo", "files.read", _passthrough),
            )
        )
    )

    ping = meiva.install_ns.ping  # type: ignore[attr-defined]
    assert is_recorder(ping)  # the recorder is the outermost layer
    assert not is_recorder(ping.__wrapped__)  # ... with the wrap under it
    assert is_recorder(meiva.files.read)
    assert ping() == "w(pong)"
    # one count per agent call, not one per layer
    assert [event.attributes["fn"] for event in emitted_events] == ["install_ns.ping"]

    install.uninstall()

    # The recorder came off before the wraps were undone, so the framework callable is restored to
    # the very object it was, not to a recorder proxy or a stale chain.
    assert meiva.files.read is original_read
    assert not is_recorder(original_read)
    assert wraps.wrappers() == {}


def test_wrap_layers_stack_in_declaration_order_later_outermost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_probe_namespace(monkeypatch, "install_ns", ping=_ping)
    wrapper_a, wrapper_b, wrapper_c = _tag("a"), _tag("b"), _tag("c")

    _install(
        SdkSurface(
            wraps=(
                SdkWrap("alpha", "install_ns.ping", wrapper_a),
                SdkWrap("beta", "install_ns.ping", wrapper_b),
                SdkWrap("beta", "install_ns.ping", wrapper_c),
            )
        )
    )

    assert meiva.install_ns.ping() == "c(b(a(pong)))"  # type: ignore[attr-defined]
    # The curated `meiva.extend` views report the same chain, innermost first.
    assert meiva.extend.stack("install_ns.ping") == [
        ("alpha", wrapper_a),
        ("beta", wrapper_b),
        ("beta", wrapper_c),
    ]
    assert meiva.extend.wrappers()["install_ns.ping"] == meiva.extend.stack("install_ns.ping")

    install.uninstall()

    assert meiva.extend.stack("install_ns.ping") == []
    assert "install_ns.ping" not in meiva.extend.wrappers()


def test_a_surface_with_an_unwrappable_target_is_rolled_back_whole() -> None:
    before = _surface_snapshot()
    surface = SdkSurface(
        wraps=(
            SdkWrap("demo", "files.read", _passthrough),
            SdkWrap("demo", "no_such_namespace.fn", _passthrough),
        )
    )

    with pytest.raises(Exception, match="no_such_namespace"):
        _install(surface)

    assert installed() is None
    assert wraps.wrappers() == {}
    _assert_surface_unchanged(before)


def test_load_extensions_installs_metering() -> None:
    """`load_extensions` installs the SDK-usage recorder over the final `meiva.*` surface, so every
    agent's SDK calls get metered."""
    from meiva.sdk_surface import extensions

    expected_clients = ClientSet()
    extensions.load_extensions(clients=expected_clients, sampling=fixed_sampling_owner())

    installation = installed()
    assert installation is not None
    assert installation.clients is expected_clients
    assert installation.metered, "the recorder was installed over the surface"
