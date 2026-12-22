from __future__ import annotations

import pytest

from base.lm.decision.providers.registry import build_decision_catalog
from base.paths import meiva_home


def test_the_builtin_decision_providers() -> None:
    catalog = build_decision_catalog(home=meiva_home())
    expected_specs: dict[str, tuple[int, int, int | None, frozenset[str]]] = {
        "jev-1.13.0": (32_000, 64_000, None, frozenset()),
        "liquid-d1.2-ultra": (65_536, 65_536, 128, frozenset({"image", "audio"})),
        "liquid-d1.2": (65_536, 65_536, 128, frozenset({"image", "audio"})),
        "baseten-bison-1": (131_072, 131_072, 256, frozenset({"image"})),
        "drex-max-v1.2": (262_144, 262_144, 512, frozenset({"image"})),
        "gpt-6-luna-decisions": (272_000, 272_000, None, frozenset({"image"})),
        "gemini-decision-1": (
            256_000,
            256_000,
            1000,
            frozenset({"image", "audio", "video", "pdf"}),
        ),
        "gemini-decision-2": (
            256_000,
            256_000,
            1000,
            frozenset({"image", "audio", "video", "pdf"}),
        ),
    }

    assert set(catalog.models) == set(expected_specs)
    assert set(catalog.key_envs) == {
        "TYPESAFE_API_KEY",
        "OPENAI_API_KEY",
        "LOCAL_DECISION_API_KEY",
        "GEMINI_API_KEY",
        "LIQUID_API_KEY",
        "BASETEN_API_KEY",
        "NACE_API_KEY",
    }
    actual_specs = {
        model_id: (spec.context_window, spec.request_limit, spec.max_questions, spec.media_types)
        for model_id, spec in catalog.models.items()
    }
    assert actual_specs == expected_specs


@pytest.mark.parametrize(
    ("model", "rate", "checked_at"),
    [
        ("jev-1.13.0", 0.042, "2026-10-11"),
        ("gpt-6-luna-decisions", 0.10, "2026-10-11"),
        ("liquid-d1.2-ultra", 0.042, "2026-11-29"),
        ("liquid-d1.2", 0.02, "2026-11-29"),
        ("baseten-bison-1", 0.10, "2026-11-29"),
        ("drex-max-v1.2", 0.03, "2026-11-29"),
        ("gemini-decision-1", 0.10, "2026-11-12"),
        ("gemini-decision-2", 0.10, "2026-12-16"),
    ],
)
def test_repo_decision_prices_are_input_only_with_provenance(
    model: str, rate: float, checked_at: str
) -> None:
    catalog = build_decision_catalog(home=meiva_home())

    rates = catalog.prices.rates_at(model, None, 1_000)
    assert rates is not None
    assert rates.as_tuple() == (rate, rate, 0.0)
    provenance = catalog.prices.provenance(model)
    assert provenance is not None
    assert provenance[1] == checked_at
