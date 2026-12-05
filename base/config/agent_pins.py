"""An agent's framework config pins: its two stored maps merged into the flat pin map.

Many agents' turns share one host process. The host resolves the stored overlay over
the birth configuration and builds each agent's slices in `base/host/env/agent_slices.py`.
The model must come from those stored pins. Live Settings fields without a pin
continue to follow the process configuration. Pins are validated before storage and
read back as stored.

This projection covers model selection and framework `Settings` fields. Plugins
resolve their own configuration in `base/packages/plugins/config_view.py`.

Enforcement: `scripts/lint/turn_scoped_config.py` forbids reading a `per_agent` field through the
bare singleton from the turn-scoped packages — those reads come from the agent's slices.
"""

from __future__ import annotations

from collections.abc import Mapping

import base.config.config_registry as _config_registry
from base.config.config_registry import Lifecycle, per_agent_field_names, schema_extra


# meiva:note
# The per-agent lifecycle class of a `per_agent=True` field.
def field_lifecycle(name: str) -> Lifecycle:
    extra = schema_extra(_config_registry.fields()[name].info)
    if extra.get("per_agent") is not True:
        raise KeyError(f"config field {name!r} is not per_agent — it has no lifecycle class")
    lifecycle = extra.get("lifecycle")
    if lifecycle == "frozen":
        return "frozen"
    if lifecycle == "live":
        return "live"
    raise RuntimeError(f"config field {name!r} has invalid lifecycle {lifecycle!r}")


# meiva:note
# Per-agent field names whose value is resolved once at spawn and replayed for
# the agent's life — the set `base/agents/model/birth_config.py` stamps into
# `agents_meta.birth_config`.
def frozen_field_names() -> set[str]:
    return {n for n in per_agent_field_names() if field_lifecycle(n) == "frozen"}


# meiva:note
# Per-agent field names re-read from current cluster config at every process
# start (absent an explicit overlay). The complement of `frozen_field_names`.
def live_field_names() -> set[str]:
    return {n for n in per_agent_field_names() if field_lifecycle(n) == "live"}


def resolve_agent_config_pins(
    config_overlay: Mapping[str, object] | None,
    birth_config: Mapping[str, object] | None,
) -> dict[str, object]:
    """Merge an agent's two stored config maps into the flat pin map.

    birth_config first, config_overlay on top. Keep the model selection and framework `Settings` fields.
    plugin-scope overlay keys (dotted `plugin.field` or plugin-owned flat keys)
    are not pinnable through this view yet and are dropped here — the hosted
    host applies them via the plugin path separately.

    Unknown keys are dropped rather than raised: the maps were validated at
    write time (`validate_config_overlay`), so an unknown key here means the
    field was deleted from Settings after the overlay was stored. Reading old
    stored configuration does not restore a deleted field.
    """
    fields = _config_registry.fields()
    pins: dict[str, object] = {}
    for source in (birth_config, config_overlay):
        if not source:
            continue
        for key, value in source.items():
            if key == "llm_model" or key in fields:
                pins[key] = value
    return pins
