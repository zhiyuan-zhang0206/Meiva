"""The static provider registry installs every built-in provider and nothing else."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from base.lm.providers.registry import build_model_catalog, chat_provider_key_envs

_CHAT_PREFIXES = {
    "claude-",
    "deepseek-",
    "gemini-",
    "glm-",
    "gpt-",
    "kimi-",
    "mimo-",
    "qwen3.8-",
}
_DECISION_PREFIXES = {
    "baseten-",
    "drex-",
    "gemini-",
    "gpt-",
    "jev-",
    "liquid-",
    "local-decision-",
}


def test_catalog_resolves_exactly_the_builtin_prefixes(tmp_path: Path) -> None:
    catalog = build_model_catalog(home=tmp_path)

    assert set(catalog.bindings) == _CHAT_PREFIXES
    assert set(catalog.decision_providers) == _DECISION_PREFIXES
    for prefix in _CHAT_PREFIXES:
        assert any(model.startswith(prefix) for model in catalog.models), prefix


def test_chat_key_envs_are_the_catalog_bindings_without_a_catalog_build(tmp_path: Path) -> None:
    assert chat_provider_key_envs() == {
        binding.key_env for binding in build_model_catalog(home=tmp_path).bindings.values()
    }
    assert chat_provider_key_envs() == {
        "ANTHROPIC_API_KEY",
        "DASHSCOPE_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GLM_API_KEY",
        "MIMO_API_KEY",
        "MOONSHOT_API_KEY",
        "OPENAI_API_KEY",
    }


def test_catalogs_are_independent_values(tmp_path: Path) -> None:
    assert build_model_catalog(home=tmp_path).models.keys() == (
        build_model_catalog(home=tmp_path).models.keys()
    )


def test_local_decision_models_come_from_the_home_config_image(tmp_path: Path) -> None:
    model = "local-decision-laya-abc123"
    assert model not in build_model_catalog(home=tmp_path).decision_models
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

    assert model in build_model_catalog(home=tmp_path).decision_models


def test_an_invalid_local_decision_config_refuses_the_catalog(tmp_path: Path) -> None:
    image = tmp_path / "configs" / "lm_typesafe" / "config.json"
    image.parent.mkdir(parents=True)
    image.write_text('{"local_endpoint": "invalid", "local_models": {}}')

    with pytest.raises(ValueError, match="LocalDecisionConfig"):
        build_model_catalog(home=tmp_path)
    image.write_text("{}")
    assert "jev-1.13.0" in build_model_catalog(home=tmp_path).decision_models
