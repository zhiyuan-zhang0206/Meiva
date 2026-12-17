# meiva:link base/packages/plugins/docs/plugin-config/plugin-config.md
from __future__ import annotations

import os
import sys

import pytest

from base.paths import meiva_home


def gateway_overlay() -> None:
    from base.config import ConfigBoot
    from base.lm.providers.registry import build_model_catalog
    from base.packages.plugins.config_registration import validate_config_overlay
    from base.packages.plugins.plugin_errors import InvalidConfigOverlay

    boot = ConfigBoot(environment=dict(os.environ))
    boot.boot()
    assert not boot.view.has_domain("web")
    assert not boot.view.has_domain("sandbox")
    models = build_model_catalog(home=meiva_home()).models
    if sys.argv[1] == "declaring-model":
        validate_config_overlay(
            {"exec_timeout_seconds": 25.0}, configs={}, models=models, home=meiva_home()
        )
        with pytest.raises(InvalidConfigOverlay, match="exec_timeout_seconds"):
            validate_config_overlay(
                {"exec_timeout_seconds": "bogus"}, configs={}, models=models, home=meiva_home()
            )
    elif sys.argv[1] == "validators":
        validate_config_overlay(
            {"skills_to_expand_at_start": "a,b"}, configs={}, models=models, home=meiva_home()
        )
        validate_config_overlay(
            {"exec_timeout_seconds": 25.0}, configs={}, models=models, home=meiva_home()
        )
        with pytest.raises(InvalidConfigOverlay, match="only accepts"):
            validate_config_overlay(
                {"eval_network_allowlist": ["web", "shell"]},
                configs={},
                models=models,
                home=meiva_home(),
            )
        with pytest.raises(InvalidConfigOverlay, match="exec_node_timeout_seconds"):
            validate_config_overlay(
                {"exec_timeout_seconds": 1200.0},
                configs={},
                models=models,
                home=meiva_home(),
            )
    else:
        raise ValueError("unknown gateway overlay case")


gateway_overlay()
