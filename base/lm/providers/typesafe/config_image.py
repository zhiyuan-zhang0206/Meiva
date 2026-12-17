"""Read the operator's local decision registrations from their config image."""

from __future__ import annotations

from pathlib import Path

from .default_config import LocalDecisionConfig

_PLUGIN_NAME = "lm_typesafe"


# meiva:note
# The image path is the one the plugin config store has always used for this provider
# (`base/packages/plugin_config_images.py:config_image_path`), so an operator's existing
# `configs/lm_typesafe/config.json` keeps registering local decision models. A missing image is
# the default (no local service); an unreadable or invalid one raises.
def read_local_decision_config(*, home: Path) -> LocalDecisionConfig:
    path = home.resolve() / "configs" / _PLUGIN_NAME / "config.json"
    try:
        content = path.read_text()
    except FileNotFoundError:
        return LocalDecisionConfig()
    return LocalDecisionConfig.model_validate_json(content)
