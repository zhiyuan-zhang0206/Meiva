"""Agent-setting test helpers over the owning defaults in `base.host.env.agent_slices`."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import fields
from typing import Any

import pytest

from base.host.env.agent_env import ModelOverrides
from base.host.env.agent_slices import (
    AGENT_SETTING_DEFAULTS,
    SETTING_DOMAINS,
    AgentSlices,
    agent_default_reader,
    setting_default,
)

__all__ = [
    "SettingValues",
    "data_plane_environment",
    "defaults",
    "fixture_slices",
    "model_overrides",
    "setting_values",
]


def setting_bool(name: str) -> bool:
    value = setting_default(name)
    if not isinstance(value, bool):
        raise TypeError(f"agent setting {name!r} is not a boolean")
    return value


def setting_int(name: str) -> int:
    value = setting_default(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"agent setting {name!r} is not an integer")
    return value


def setting_float(name: str) -> float:
    value = setting_default(name)
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise TypeError(f"agent setting {name!r} is not a number")
    return float(value)


def setting_str(name: str) -> str:
    value = setting_default(name)
    if not isinstance(value, str):
        raise TypeError(f"agent setting {name!r} is not a string")
    return value


# meiva:note
# The environment a reader that takes a mapping is handed: this process's own, carrying the
# throwaway data plane the test requested.
def data_plane_environment() -> dict[str, str]:
    return dict(os.environ)


# meiva:note
# One test's explicit agent-setting values. A missing name is a programming error, so a test that
# asks for a setting the agent runtime does not own fails loudly.
class SettingValues:
    def __init__(self, values: Mapping[str, object] | None = None) -> None:
        self._values: dict[str, object] = {
            name: setting_default(name) for name in AGENT_SETTING_DEFAULTS
        }
        if values:
            self._values.update(values)

    def service_field_value(self, name: str) -> object:
        if name not in self._values:
            raise KeyError(name)
        return self._values[name]

    def with_fields(self, **changes: object) -> SettingValues:
        unknown = sorted(set(changes) - set(AGENT_SETTING_DEFAULTS))
        if unknown:
            raise TypeError(f"not agent setting fields: {unknown}")
        return SettingValues({**self._values, **changes})


@pytest.fixture
def setting_values() -> SettingValues:
    return SettingValues()


# meiva:note
# A `(domain, field)` reader returning the owning default, with optional `domain__field=value`
# overrides for one test.
# meiva:link tests/docs/test-fixtures/history-dump-isolation.md
def defaults(**changes: Any) -> Callable[[str, str], Any]:
    # The suite isolates two production defaults: history dumping stays off and a normal
    # execution times out at 60s so timeout tests stay short. Production owns the defaults.
    suite: dict[str, object] = {"history_dump_enabled": False, "exec_timeout_seconds": 60.0}
    explicit: dict[str, object] = {}
    for key, value in changes.items():
        domain, _, field = key.partition("__")
        if field not in AGENT_SETTING_DEFAULTS:
            raise TypeError(f"unknown agent setting {key!r}")
        if SETTING_DOMAINS[field] != domain:
            raise TypeError(
                f"{key!r} names the wrong domain for {field!r}: "
                f"it belongs to {SETTING_DOMAINS[field]!r}"
            )
        explicit[field] = value

    def read(domain: str, field: str) -> Any:
        if field in explicit:
            return explicit[field]
        if field in suite:
            return suite[field]
        return agent_default_reader(domain, field)

    return read


def model_overrides(**changes: Any) -> ModelOverrides:
    known = {field.name for field in fields(ModelOverrides)}
    unknown = sorted(set(changes) - known)
    if unknown:
        raise TypeError(f"not ModelOverrides fields: {unknown}")
    return ModelOverrides.from_pins(changes)


def fixture_slices(
    pins: Mapping[str, object] | None = None,
    *,
    default_reader: Callable[[str, str], object] = agent_default_reader,
) -> AgentSlices:
    return AgentSlices.resolve(
        {"llm_model": "deepseek-flash", **(pins or {})},
        default_reader=default_reader,
    )
