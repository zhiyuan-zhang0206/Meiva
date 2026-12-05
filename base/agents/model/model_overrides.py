"""An agent's explicit tuning values, for the endpoints that show what the agent runs with.

The gateway and the insights service hold no agent domain of the config, so they read only what
the agent pins; a value the agent does not pin falls to the model's registry default, as the
cluster-wide display does.
"""

from __future__ import annotations

from collections.abc import Mapping

from base.config.agent_pins import resolve_agent_config_pins
from base.host.env.agent_slices import ModelOverrides


def agent_overrides(
    config_overlay: Mapping[str, object] | None, birth_config: Mapping[str, object] | None
) -> ModelOverrides:
    """The overrides held by an agent's two stored config maps (overlay over birth config)."""
    return ModelOverrides.from_pins(resolve_agent_config_pins(config_overlay, birth_config))
