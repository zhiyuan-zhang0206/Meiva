from __future__ import annotations

import contextlib
import inspect
import io

import pytest

import meiva
import meiva.agents
import meiva.self
from meiva.agents import AgentRow
from meiva.sdk_surface import process_context


def test_spawn_has_machine_arg() -> None:
    sig = inspect.signature(meiva.agents.spawn)
    assert "machine" in sig.parameters, sig
    assert "machine" in (inspect.getdoc(meiva.agents.spawn) or "").lower()


def test_self_exports_machine_consts() -> None:
    assert "MACHINE_SPEC" in meiva.self.__all_for_meiva__
    from base.api_contracts.machine_identity import MachineFacts
    from meiva.support.context import MeivaContext

    machine = MachineFacts.of(
        name="test",
        role=frozenset({"gateway"}),
        host="localhost",
        description=None,
    )
    prior = getattr(meiva, "context", None)
    process_context.bind_context(MeivaContext(machine=machine))
    try:
        assert meiva.self.MACHINE_SPEC == ("test", "")
    finally:
        process_context.unbind_context()
        if prior is not None:
            process_context.bind_context(prior)


@pytest.mark.usefixtures("sdk_model_owner")
def test_agents_help_mentions_machines() -> None:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        meiva.help(meiva.agents)
    text = buf.getvalue().lower()
    assert "machine" in text, text


def test_peer_directory_row_has_only_identity_fields() -> None:
    assert set(AgentRow.model_fields) == {"uuid", "alias", "label"}
