# meiva:link meiva/tests/fixtures/docs/sdk-composition.md

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from random import SystemRandom

import meiva
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.machine_identity import MachineIdentityReader
from base.clock import Clock
from base.paths.home import resolve_meiva_home
from base.tests.agent_identity import fixture_identity
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.clients import ClientSet
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.tests.fixtures.sdk_clients import default_clients


# meiva:note
# Clients with the module defaults, for a pinned agent whose test supplied none.
def snapshot_clients() -> ClientSet:
    return default_clients()


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def pin_agent(
    agent_id: int | None,
    *,
    owns_loop: bool = True,
    actor: str | None = None,
    clock_factory: Callable[[], Clock] | None = None,
    clients: ClientSet | None = None,
    host_identity: MachineIdentityReader | None = None,
    harness: Harness = Harness.MEIVA,
    meiva_home: Path | None = None,
) -> None:
    raw_bound = _object_of(getattr, meiva, "context", None)
    bound = raw_bound if isinstance(raw_bound, MeivaContext) else None
    process_context.bind_context(
        MeivaContext(
            meiva_home=resolve_meiva_home() if meiva_home is None else meiva_home,
            identity=fixture_identity(agent_id, owns_loop=owns_loop, actor=actor, home=meiva_home),
            harness=harness,
            host_identity=host_identity
            if host_identity is not None
            else (None if bound is None else bound.host_identity),
            clients=clients
            if clients is not None
            else (bound.clients if bound else snapshot_clients()),
            clock_factory=(
                clock_factory
                if clock_factory is not None
                else (None if bound is None else bound.clock_factory)
            ),
            rng=SystemRandom() if bound is None or bound.rng is None else bound.rng,
            user_home=Path.home(),
            environ=os.environ if bound is None or bound.environ is None else bound.environ,
        )
    )


def pin_no_identity() -> None:
    process_context.unbind_context()
