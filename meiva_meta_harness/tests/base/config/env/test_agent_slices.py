# meiva:note
# `AgentSlices.resolve`: an agent's pin wins for the fields it holds, every other field is the
# owning default in `base.host.env.agent_slices`.

from __future__ import annotations

from dataclasses import asdict, fields
from typing import Any, cast

import pytest

from base.host.env.agent_slices import (
    CHILD_SETTING_NAMES,
    SETTING_DOMAINS,
    AgentBrain,
    AgentSlices,
    LaunchedFields,
    ModelOverrides,
    agent_default_reader,
    agent_setting,
    child_settings,
    setting_default,
)

_read_default = agent_default_reader


def _default(name: str) -> Any:
    return setting_default(name)


_NOT_SLICES = {"_brain", "pins", "_default_reader"}


def _slice_values(slices: AgentSlices) -> dict[str, object]:
    groups = {
        "prompt": slices.prompt,
        "memory": slices.memory,
        "skill_recall": slices.skill_recall,
        "history_dump": slices.history_dump,
        "llm_policy": slices.llm_policy,
        "overrides": slices.overrides,
        "sandbox": slices.sandbox,
        "kernel": slices.kernel,
    }
    assert set(groups) == {group.name for group in fields(slices)} - _NOT_SLICES
    return {name: value for group in groups.values() for name, value in asdict(group).items()}


def _slice_fields() -> list[str]:
    return list(_slice_values(AgentSlices.resolve(default_reader=_read_default)))


def _read_slice(slices: AgentSlices, name: str) -> Any:
    values = _slice_values(slices)
    assert name in values, name
    return values[name]


def _expected(name: str, pins: dict[str, Any]) -> Any:
    value = pins[name] if name in pins else _default(name)
    return tuple(cast("list[Any]", value)) if isinstance(value, list) else value


def _pinned_value(name: str) -> Any:
    current = _default(name)
    if isinstance(current, bool):
        return not current
    if isinstance(current, int):
        return current + 7
    if isinstance(current, float):
        return current + 1.5
    if isinstance(current, list):
        return ["pinned", name]
    return f"pinned-{name}"


def test_unpinned_fields_read_the_owning_defaults() -> None:
    slices = AgentSlices.resolve(default_reader=_read_default)
    for name in _slice_fields():
        assert _read_slice(slices, name) == _expected(name, {}), name


def test_explicit_brain_uses_its_owner_without_changing_other_defaults() -> None:
    first = AgentBrain("first-owner-model")
    second = AgentBrain("second-owner-model")
    first_slices = AgentSlices.resolve(brain=first, default_reader=_read_default)
    second_slices = AgentSlices.resolve(brain=second, default_reader=_read_default)
    assert first_slices.brain is first
    assert second_slices.brain is second
    for name in _slice_fields():
        if name != "llm_model":
            assert _read_slice(first_slices, name) == _expected(name, {}), name
            assert _read_slice(second_slices, name) == _expected(name, {}), name


def test_every_pinned_field_reads_its_pin() -> None:
    pins = {name: _pinned_value(name) for name in _slice_fields()}
    slices = AgentSlices.resolve(pins, default_reader=_read_default)
    for name in _slice_fields():
        assert _read_slice(slices, name) == _expected(name, pins), name


@pytest.mark.parametrize("parity", [0, 1])
def test_a_partial_pin_map_pins_some_fields_and_leaves_the_rest_default(parity: int) -> None:
    names = _slice_fields()
    pins = {name: _pinned_value(name) for i, name in enumerate(names) if i % 2 == parity}
    slices = AgentSlices.resolve(pins, default_reader=_read_default)
    for name in names:
        assert _read_slice(slices, name) == _expected(name, pins), name


def test_list_settings_are_frozen_into_tuples() -> None:
    slices = AgentSlices.resolve({"sdk_disable": ["meiva.x", "meiva.y"]})
    assert slices.prompt.sdk_disable == ("meiva.x", "meiva.y")


def test_read_serves_a_setting_no_slice_names_from_the_pin_else_the_default() -> None:
    assert AgentSlices.resolve().read("sandbox", "exec_node_timeout_seconds") == _default(
        "exec_node_timeout_seconds"
    )
    pinned = AgentSlices.resolve({"exec_node_timeout_seconds": 123.5})
    assert pinned.read("sandbox", "exec_node_timeout_seconds") == 123.5


def test_overrides_from_pins_reads_only_the_pins() -> None:
    overrides = ModelOverrides.from_pins({"auto_compact_fraction": 0.7, "unrelated": 1})
    assert overrides.auto_compact_fraction == 0.7
    assert overrides.reasoning_effort is None
    assert ModelOverrides.from_pins(None) == ModelOverrides.from_pins({})


def test_resolved_slices_keep_their_values_and_unsliced_reads_follow_their_default_reader() -> None:
    values = {"history_dump_keep": 4, "exec_timeout_seconds": 101.0}

    def read(domain: str, field: str) -> Any:
        if field in values:
            return values[field]
        return _read_default(domain, field)

    a = AgentSlices.resolve(default_reader=read)
    pinned = AgentSlices.resolve(
        {"exec_timeout_seconds": 25.0, "exec_node_timeout_seconds": 703.0},
        default_reader=read,
    )
    values["history_dump_keep"] = 12
    values["exec_timeout_seconds"] = 404.0
    values["exec_node_timeout_seconds"] = 804.0
    assert a.history_dump.history_dump_keep == 4
    assert a.sandbox.exec_timeout_seconds == 101.0
    assert AgentSlices.resolve(default_reader=read).history_dump.history_dump_keep == 12
    assert AgentSlices.resolve(default_reader=read).sandbox.exec_timeout_seconds == 404.0
    assert a.read("sandbox", "exec_node_timeout_seconds") == 804.0
    assert pinned.read("sandbox", "exec_node_timeout_seconds") == 703.0
    assert agent_setting("exec_timeout_seconds", default_reader=read) == 404.0


def test_fully_pinned_reads_never_call_the_default_reader() -> None:
    def unexpected_default(domain: str, field: str) -> Any:
        raise AssertionError(f"unexpected default read: {domain}.{field}")

    pins = {name: _pinned_value(name) for name in _slice_fields()}
    pins["llm_model"] = "pinned-model"
    slices = AgentSlices.resolve(pins, default_reader=unexpected_default)
    assert slices.brain.llm_model == pins["llm_model"]
    assert slices.read("lm", "llm_model") == pins["llm_model"]
    assert agent_setting("llm_model", pins, default_reader=unexpected_default) == pins["llm_model"]


def test_child_settings_deliver_the_pin_else_the_default_for_every_setting_the_child_reads() -> (
    None
):
    slices = AgentSlices.resolve({"llm_model": "pinned-model", "sdk_disable": ["web"]})

    delivered = child_settings(slices)

    assert set(delivered) == {"llm_model", *CHILD_SETTING_NAMES}
    assert delivered["llm_model"] == "pinned-model"
    assert delivered["sdk_disable"] == ["web"]
    assert delivered["context_file_max_chars"] == _default("context_file_max_chars")


def test_launched_fields_refuse_a_setting_the_launch_did_not_deliver() -> None:
    fields_ = LaunchedFields({"sdk_disable": []})

    assert fields_.service_field_value("sdk_disable") == []
    with pytest.raises(KeyError, match="message_timestamps"):
        fields_.service_field_value("message_timestamps")


def test_setting_domains_cover_every_default() -> None:
    from base.host.env.agent_slices import AGENT_SETTING_DEFAULTS

    assert set(SETTING_DOMAINS) == set(AGENT_SETTING_DEFAULTS)
    assert set(_slice_fields()) <= set(SETTING_DOMAINS)
