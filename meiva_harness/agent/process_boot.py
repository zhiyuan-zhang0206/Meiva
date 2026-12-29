from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeGuard

from base.host.env.agent_slices import agent_setting
from meiva.sdk_surface.lifecycle.members import sdk_disable


# meiva:note
# The tuple twin of `base.host.boundary.json_values.is_object_list`: the registry hands a list
# setting back as a tuple (`agent_slices._value`), and a TypeGuard is what turns `object` into a
# sequence of `object` instead of a sequence of `Unknown`.
def _is_sequence(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list | tuple)


# meiva:note
# A per-agent setting the config registry declares as a list of names. `agent_setting` answers
# `object` (its reader is the SDK config authority), so a value of another shape stops the boot
# naming the setting instead of iterating a string into single characters.
def _names(value: object, setting: str) -> list[str]:
    if not _is_sequence(value):
        raise TypeError(f"{setting} must be a list of names, got {type(value).__name__}")
    names = [item for item in value if isinstance(item, str)]
    if len(names) != len(value):
        raise TypeError(f"{setting} must hold only names")
    return names


def apply_per_agent_sdk_disable(*, default_reader: Callable[[str, str], object]) -> None:
    configured = agent_setting("sdk_disable", default_reader=default_reader)
    sdk_disable.apply_sdk_disable(_names(configured, "sdk_disable"))
