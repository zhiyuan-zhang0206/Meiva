"""Machine SDK reads require a context, without requiring an agent or plugins."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

import meiva.self as self_mod
from base.api_contracts.runtime.machine_identity import MachineFacts
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.process.model.context import MeivaContext


@pytest.fixture
def restore_context() -> Iterator[None]:
    prior = process_context.unbind_context()
    if prior is not None:
        process_context.bind_context(prior)
    try:
        yield
    finally:
        process_context.unbind_context()
        if prior is not None:
            process_context.bind_context(prior)


def _machine(name: str, description: str | None) -> MachineFacts:
    return MachineFacts.of(
        name=name,
        host="localhost",
        description=description,
    )


@pytest.mark.usefixtures("restore_context")
def test_machine_spec_tuple_with_description() -> None:
    process_context.bind_context(
        MeivaContext(host_identity=_machine("test-host", "voice IO + browser"))
    )
    spec = self_mod.MACHINE_SPEC
    assert spec == ("test-host", "voice IO + browser")
    assert isinstance(spec, self_mod.MachineSpec)
    assert (spec.name, spec.description) == ("test-host", "voice IO + browser")
    name, description = spec
    assert name == "test-host" and description == "voice IO + browser"
