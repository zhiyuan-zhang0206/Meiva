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


@pytest.mark.parametrize(
    ("model", "context", "levels", "default", "cutoff", "threshold", "standard", "long"),
    [
        (
            "grok-4.7",
            500_000,
            ("low", "medium", "high", "xhigh"),
            "high",
            "2026-05",
            200_000,
            (2.0, 0.50, 6.0),
            (4.0, 1.0, 12.0),
        ),
        (
            "grok-5-beta",
            576_000,
            ("low", "medium", "high", "max"),
            "medium",
            None,
            256_000,
            (1.0, 0.10, 3.0),
            (2.0, 0.20, 6.0),
        ),
    ],
)
def test_grok_catalog(
    tmp_path: Path,
    model: str,
    context: int,
    levels: tuple[str, ...],
    default: str,
    cutoff: str | None,
    threshold: int,
    standard: tuple[float, float, float],
    long: tuple[float, float, float],
) -> None:
    catalog = build_model_catalog(home=tmp_path)
    binding = catalog.bindings["grok-"]
    assert binding.display_name == "Grok"
    assert binding.key_env == "XAI_API_KEY"
    assert "XAI_API_KEY" in catalog.key_envs
    assert model in catalog.supported_models["grok"]
    spec = catalog.models[model]
    assert (spec.context_window, spec.effort_levels, spec.tuning.reasoning_effort) == (
        context,
        levels,
        default,
    )
    assert catalog.knowledge_cutoffs.get(model) == cutoff
    assert spec.media_types == frozenset({"image"})
    assert catalog.prices.entries[model].vendor == "grok"
    for input_tokens, expected in ((threshold - 1, standard), (threshold, long)):
        rates = catalog.prices.rates_at(model, input_tokens=input_tokens)
        assert rates is not None
        assert rates.as_tuple() == expected
