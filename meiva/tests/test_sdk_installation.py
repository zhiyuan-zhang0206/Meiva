"""The SDK installation owns recording, the project-context reader and skill roots."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

import meiva
from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from meiva.sdk_surface import install, skill_sources
from meiva.sdk_surface.installation import NO_SURFACE, SdkSurface, installed
from meiva.support.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva.tests.fixtures.probe_namespace import add_probe_namespace
from meiva.tests.fixtures.sdk import sdk_environment as sdk_environment


@pytest.fixture(autouse=True)
def _surface(sdk_environment: object) -> Iterator[None]:
    """Start from bare callables and close any installation before the SDK context."""
    assert installed() is None
    try:
        yield
    finally:
        _ = install.uninstall()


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


_CORE_DIR = Path(meiva.__file__).resolve().parent


def _is_core_module(name: str) -> bool:
    """Whether a loaded module is backed by a file of the core `meiva` package."""
    module = sys.modules.get(name)
    if module is None:
        return False
    if isinstance(module.__file__, str):
        return Path(module.__file__).resolve().is_relative_to(_CORE_DIR)
    spec = module.__spec__
    return spec is not None and any(
        Path(location).resolve().is_relative_to(_CORE_DIR)
        for location in spec.submodule_search_locations or ()
    )


@dataclass(frozen=True)
class _SurfaceSnapshot:
    names: list[str]
    self_names: list[str]
    files_read: object
    self_attrs: set[str]
    roots: list[Path]
    modules: set[str]


def _surface_snapshot() -> _SurfaceSnapshot:
    """Everything an install may write that a test can observe from outside."""
    return _SurfaceSnapshot(
        names=list(meiva.__all_for_meiva__),
        self_names=list(meiva.self.__all_for_meiva__),
        files_read=meiva.files.read,
        self_attrs=set(vars(meiva.self)),
        roots=skill_sources.roots(),
        modules={name for name in sys.modules if name.startswith("meiva.")},
    )


def _assert_surface_unchanged(before: _SurfaceSnapshot) -> None:
    """The surface is what it was before the install.

    A core module that was imported for the first time since `before` (the first skill-root scan
    imports `meiva.skills.skill_index`, whichever test reaches it first on a worker) is a lazy import,
    not an install leftover.
    """
    after = _surface_snapshot()
    modules = {
        name for name in after.modules if name in before.modules or not _is_core_module(name)
    }
    assert replace(after, modules=modules) == before


def test_an_install_is_fully_removed_by_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _surface_snapshot()
    add_probe_namespace(monkeypatch, "install_ns", ping=_ping)
    root = tmp_path / "skills"
    root.mkdir()
    surface = SdkSurface(
        skill_sources=(lambda: [root],),
    )

    _install(surface)

    assert installed() is not None
    assert meiva.install_ns.ping() == "pong"  # type: ignore[attr-defined]
    assert root in skill_sources.roots()

    install.uninstall()

    assert installed() is None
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


def test_load_extensions_installs_metering() -> None:
    """`load_extensions` installs the SDK-usage recorder over the final `meiva.*` surface, so every
    agent's SDK calls get metered."""
    from meiva.sdk_surface import extensions

    extensions.load_extensions(sampling=fixed_sampling_owner())

    installation = installed()
    assert installation is not None
    assert installation.metered, "the recorder was installed over the surface"
