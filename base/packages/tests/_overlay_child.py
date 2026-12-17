from __future__ import annotations

import sys

from base.lm.providers import registry
from base.packages.plugins.config_registration import validate_config_overlay
from base.paths import meiva_home

assert not hasattr(registry, "_STATE"), "catalog has no ambient holder"
catalog = registry.build_model_catalog(home=meiva_home())
validate_config_overlay({"llm_model": "deepseek-flash"}, models=catalog.models, home=meiva_home())
sys.stdout.write("ok\n")
