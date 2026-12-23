"""The static provider registry installs every built-in provider and nothing else."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_harness.lm.providers.registry import build_model_catalog


def test_local_decision_models_come_from_the_home_config_image(tmp_path: Path) -> None:
    model = "local-decision-laya-abc123"
    assert model not in build_model_catalog(home=tmp_path).decisions.models
    image = tmp_path / "configs" / "lm_typesafe" / "config.json"
    image.parent.mkdir(parents=True)
    image.write_text(
        json.dumps(
            {
                "local_endpoint": "http://127.0.0.1:8000/v1/systemone",
                "local_models": {
                    model: {
                        "wire_model": "multilingual",
                        "response_model": "laya-rl-agent",
                        "revision": "a" * 40,
                        "context_window": 1_024,
                        "max_request_tokens": 2_048,
                    }
                },
            }
        )
    )

    assert model in build_model_catalog(home=tmp_path).decisions.models


def test_an_invalid_local_decision_config_refuses_the_catalog(tmp_path: Path) -> None:
    image = tmp_path / "configs" / "lm_typesafe" / "config.json"
    image.parent.mkdir(parents=True)
    image.write_text('{"local_endpoint": "invalid", "local_models": {}}')

    with pytest.raises(ValueError, match="LocalDecisionConfig"):
        build_model_catalog(home=tmp_path)
    image.write_text("{}")
    assert "jev-1.13.0" in build_model_catalog(home=tmp_path).decisions.models
