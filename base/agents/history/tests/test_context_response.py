from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

from base.agents.history.context_breakdown import compute_breakdown
from base.agents.history.context_response import context_breakdown_response, read_agent_model_config
from base.db.protocols import SyncPool
from base.lm.catalog import ModelCatalog
from base.lm.registry import ModelSpec


def _pool(row: tuple[object, ...] | None) -> SyncPool:
    result = SimpleNamespace(fetchone=lambda: row)

    def execute(_sql: str, _params: tuple[object, ...]) -> SimpleNamespace:
        return result

    connection = SimpleNamespace(execute=execute)
    return cast(SyncPool, SimpleNamespace(connection=lambda: nullcontext(connection)))


def test_context_response_uses_birth_pin_and_reports_an_unknown_window_when_missing(
    model_catalog: ModelCatalog,
) -> None:
    pinned = _pool(("meiva", None, {"llm_model": "deepseek-flash"}))
    empty = compute_breakdown([], [])
    assert read_agent_model_config(pinned, 42, catalog=model_catalog)[0] == "deepseek-flash"
    assert (
        context_breakdown_response(pinned, 42, empty, catalog=model_catalog).max_input_tokens
        == model_catalog.models["deepseek-flash"].context_window
    )
    for row in (None, ("meiva", None, None)):
        missing = _pool(row)
        assert read_agent_model_config(missing, 43, catalog=model_catalog)[0] is None
        assert (
            context_breakdown_response(missing, 43, empty, catalog=model_catalog).max_input_tokens
            == 0
        )


def test_overlay_withdrawal_resolves(model_catalog: ModelCatalog) -> None:
    pool = _pool(("meiva", {"llm_model": "withdrawn-test-model"}, {"llm_model": "deepseek-flash"}))
    catalog = replace(
        model_catalog,
        models={
            **model_catalog.models,
            "history-small-test-model": ModelSpec(
                provider="test", spawnable=True, context_window=200_000
            ),
            "withdrawn-test-model": ModelSpec(
                provider="test",
                spawnable=False,
                unavailable_fallback="history-small-test-model",
            ),
        },
    )

    assert read_agent_model_config(pool, 42, catalog=catalog)[0] == "history-small-test-model"
    result = context_breakdown_response(pool, 42, compute_breakdown([], []), catalog=catalog)
    assert result.max_input_tokens == 200_000
    assert result.total_input_tokens == 0


def test_external_harness_overlay_resolves_catalog_model_and_window(
    model_catalog: ModelCatalog,
) -> None:
    cases = (
        ("claude_code", "claude-fable-5-2[1m]", "claude-fable-5-2", 1_000_000),
        ("antigravity", "gemini-4-carbon-high", "gemini-4-carbon", 1_048_576),
        ("meiva", "claude-fable-5-2[1m]", "claude-fable-5-2[1m]", 0),
        ("antigravity", "gemini-4-neon", "gemini-4-neon", 1_048_576),
        ("antigravity", "gemini-4-neon-high", "gemini-4-neon", 1_048_576),
    )
    for harness, raw_model, expected_model, expected_window in cases:
        pool = _pool((harness, {"llm_model": raw_model}, None))
        assert read_agent_model_config(pool, 42, catalog=model_catalog)[0] == expected_model
        breakdown = context_breakdown_response(
            pool,
            42,
            compute_breakdown([], []),
            catalog=model_catalog,
        )
        assert breakdown.max_input_tokens == expected_window
