# meiva:note
# `meiva.self.attach` registration: the explicit-input body (`plan_media` / `record_media`)
# takes the catalog, the agent's model, the workspace directory and the turn as values; one
# facade test exercises the process reads (`register`) against a held installation and a real
# exec-turn slot.


from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from base.host.env.tests.configuration import SettingValues
from meiva.sdk_surface.context.installation.state import Installation
from meiva.sdk_surface.context.installation.tests.installation_holder import held_installation
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.operations.attachments.attachment_transport import register
from meiva.tests.fixtures.exec_slot import unbind_exec_turn
from meiva_harness.lm.catalog import ModelCatalog

_MEDIA_MODEL = "gpt-5.6-sol"
_TEXT_ONLY_MODEL = "deepseek-v4-pro"


@pytest.fixture
def exec_turn() -> Iterator[dict[str, object]]:
    prior = process_context.ambient_context()
    update: dict[str, object] = {}
    process_context.set_state(object())
    process_context.set_state_update(update)
    yield update
    unbind_exec_turn()
    process_context.bind_context(prior)


def _pin_exec_model(model: str) -> None:
    from meiva.sdk_surface.context.process.model.context import MeivaContext

    context = process_context.ambient_context() or MeivaContext()
    process_context.bind_context(replace(context, exec_model=model))


# meiva:note
# The facade reads the held installation's catalog, the model delivered to its exec context and the exec-turn slot, then registers: one registration lands in the turn's update.
def test_register_reads_the_process_and_records_into_the_turn(
    tmp_path: Path,
    model_catalog: ModelCatalog,
    exec_turn: dict[str, object],
) -> None:
    _pin_exec_model(_MEDIA_MODEL)
    authority = SettingValues()
    image = tmp_path / "result.png"
    image.write_bytes(b"png")

    with held_installation(Installation.bare(catalog=model_catalog, authority=authority)):
        register(image, label="render result", base=tmp_path, user_home=tmp_path)

    assert exec_turn["attach"] == [{"path": str(image.resolve()), "label": "render result"}]


# meiva:note
# `register` hands the model its context carries to the gate: a text-only configuration refuses
# the registration and names that model, so a hard-coded or defaulted model would pass silently.
def test_register_gates_on_the_model_its_settings_configure(
    tmp_path: Path,
    model_catalog: ModelCatalog,
    exec_turn: dict[str, object],
) -> None:
    _pin_exec_model(_TEXT_ONLY_MODEL)
    authority = SettingValues()
    image = tmp_path / "result.png"
    image.write_bytes(b"png")

    with (
        held_installation(Installation.bare(catalog=model_catalog, authority=authority)),
        pytest.raises(RuntimeError, match=f"{_TEXT_ONLY_MODEL}.*text-only"),
    ):
        register(image, label=None, base=tmp_path, user_home=tmp_path)

    assert exec_turn == {}


# meiva:note
# `meiva.self.attach` resolves a relative path under the workspace the bound identity carries. The
# context's Meiva home differs from it, so a path built from a home would not find the file.
def test_attach_resolves_a_relative_path_under_the_identitys_workspace(
    tmp_path: Path,
    model_catalog: ModelCatalog,
    exec_turn: dict[str, object],
    unit_home: Path,
) -> None:
    from base.tests.agent_identity import fixture_workspace
    from meiva.self import attach
    from meiva.tests.fixtures.pin_agent import pin_agent

    _pin_exec_model(_MEDIA_MODEL)
    authority = SettingValues()
    context_home = tmp_path / "context-home"
    user_home = tmp_path / "user-home"
    pin_agent(7, meiva_home=unit_home)
    image = fixture_workspace(7, unit_home) / "result.png"
    image.write_bytes(b"png")
    bound = process_context.current_context()
    process_context.unbind_context()
    process_context.bind_context(
        replace(bound, meiva_home=context_home, user_home=user_home, exec_model=_MEDIA_MODEL)
    )
    assert context_home != unit_home
    assert user_home != Path.home()

    with held_installation(Installation.bare(catalog=model_catalog, authority=authority)):
        attach("result.png")

    assert exec_turn["attach"] == [{"path": str(image.resolve()), "label": None}]


# meiva:note
# `register` reads the process's own turn: outside an exec turn there is no runner to deliver the
# attachment, so it is refused before anything is recorded. The pure rule is `registers_in_turn`;
# this pins the wiring of the shell's turn check.
def test_register_in_a_turn_it_does_not_run_is_refused(
    tmp_path: Path,
    model_catalog: ModelCatalog,
) -> None:
    from meiva.tests.fixtures.pin_agent import pin_agent

    _pin_exec_model(_MEDIA_MODEL)
    authority = SettingValues()
    image = tmp_path / "result.png"
    image.write_bytes(b"png")
    pin_agent(7)
    unbind_exec_turn()

    with (
        held_installation(Installation.bare(catalog=model_catalog, authority=authority)),
        pytest.raises(RuntimeError, match="only works inside an agent turn"),
    ):
        register(image, label=None, base=tmp_path, user_home=tmp_path)
