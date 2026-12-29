# meiva:note
# Bind (or unbind) the SDK's agent identity for one test, for the components below the `meiva` facade.
# Tests of `meiva.shell`, `meiva.skills` and `meiva.mcps` cannot import the `meiva/tests` SDK fixtures
# (those import `meiva`, which imports them), and they only need to know which agent the code acts for.
# These fixtures bind a context that carries that identity, the homes the test's environment names and
# no live clients, and put the previous binding back.

from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

import pytest

from base.clock import Clock
from base.paths.home import resolve_meiva_home
from base.tests.agent_identity import fixture_identity
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.clients import ClientSet
from meiva.sdk_surface.context.process.model.context import MeivaContext

__all__ = ["BindAgent", "agent_binder", "bound_agent", "no_agent"]


# meiva:note
# Bind a context acting as `agent_id`, carrying `clients` and `clock_factory` when given, over
# `home` (the suite's own home without one).
class BindAgent(Protocol):
    def __call__(
        self,
        agent_id: int,
        *,
        clients: ClientSet | None = None,
        clock_factory: Callable[[], Clock] | None = None,
        home: Path | None = None,
    ) -> None: ...


# meiva:note
# Bind a context acting as the given agent for the length of the block; the previous binding
# returns after it. `bound_agent` is this as a fixture; a test package that completes the contexts
# it binds builds its own fixture over it.
@contextmanager
def agent_binder() -> Generator[BindAgent]:
    previous = process_context.unbind_context()

    def bind(
        agent_id: int,
        *,
        clients: ClientSet | None = None,
        clock_factory: Callable[[], Clock] | None = None,
        home: Path | None = None,
    ) -> None:
        identity = fixture_identity(agent_id, home=home)
        user_home = Path.home()
        meiva_home = resolve_meiva_home() if home is None else home
        process_context.bind_context(
            MeivaContext(
                identity=identity,
                clock_factory=clock_factory,
                user_home=user_home,
                meiva_home=meiva_home,
            )
            if clients is None
            else MeivaContext(
                identity=identity,
                clients=clients,
                clock_factory=clock_factory,
                user_home=user_home,
                meiva_home=meiva_home,
            )
        )

    try:
        yield bind
    finally:
        process_context.unbind_context()
        if previous is not None:
            process_context.bind_context(previous)


@pytest.fixture
def bound_agent() -> Iterator[BindAgent]:
    """Bind a context acting as the given agent; the previous binding returns after the test."""
    with agent_binder() as bind:
        yield bind


@pytest.fixture
def no_agent() -> Iterator[None]:
    """Run the test with no SDK context bound (a process that is no agent)."""
    previous = process_context.unbind_context()
    try:
        yield
    finally:
        process_context.unbind_context()
        if previous is not None:
            process_context.bind_context(previous)
