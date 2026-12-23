import pytest
from langchain_core.messages import AIMessage

from base.paths import meiva_home
from meiva_harness.lm.compat.stop import StopCategory, classify_stop
from meiva_harness.lm.providers.registry import build_model_catalog


def _msg(metadata: dict[str, object]) -> AIMessage:
    return AIMessage(content="x", response_metadata=metadata)


def test_anthropic_end_turn_normal():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, raw = classify_stop(
        _msg({"model_provider": "anthropic", "stop_reason": "end_turn"}), stops=model_catalog.stops
    )
    assert cat is StopCategory.NORMAL and raw == "end_turn"


def test_anthropic_max_tokens_truncated():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, _ = classify_stop(
        _msg({"model_provider": "anthropic", "stop_reason": "max_tokens"}),
        stops=model_catalog.stops,
    )
    assert cat is StopCategory.TRUNCATED


def test_anthropic_missing_corrupted():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, _ = classify_stop(_msg({"model_provider": "anthropic"}), stops=model_catalog.stops)
    assert cat is StopCategory.CORRUPTED


def test_openai_content_filter_unexpected():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, _ = classify_stop(
        _msg({"model_provider": "openai", "finish_reason": "content_filter"}),
        stops=model_catalog.stops,
    )
    assert cat is StopCategory.UNEXPECTED


def test_openai_responses_status_completed_normal():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, raw = classify_stop(
        _msg({"model_provider": "openai", "status": "completed"}), stops=model_catalog.stops
    )
    assert cat is StopCategory.NORMAL and raw == "completed"


def test_openai_responses_status_incomplete_truncated():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, _ = classify_stop(
        _msg({"model_provider": "openai", "status": "incomplete"}), stops=model_catalog.stops
    )
    assert cat is StopCategory.TRUNCATED


def test_openai_finish_reason_precedes_responses_status():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, raw = classify_stop(
        _msg(
            {
                "model_provider": "openai",
                "finish_reason": "length",
                "status": "completed",
            }
        ),
        stops=model_catalog.stops,
    )
    assert cat is StopCategory.TRUNCATED and raw == "length"


def test_gemini_stop_normal():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, raw = classify_stop(
        _msg({"model_provider": "google_genai", "finish_reason": "STOP"}), stops=model_catalog.stops
    )
    assert cat is StopCategory.NORMAL and raw == "STOP"


def test_gemini_max_tokens_truncated():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, _ = classify_stop(
        _msg({"model_provider": "google_genai", "finish_reason": "MAX_TOKENS"}),
        stops=model_catalog.stops,
    )
    assert cat is StopCategory.TRUNCATED


def test_moonshot_tool_calls_normal():
    model_catalog = build_model_catalog(home=meiva_home())
    cat, _ = classify_stop(
        _msg({"model_provider": "moonshot", "finish_reason": "tool_calls"}),
        stops=model_catalog.stops,
    )
    assert cat is StopCategory.NORMAL


def test_unknown_provider_raises():
    model_catalog = build_model_catalog(home=meiva_home())
    with pytest.raises(ValueError, match=r"ProviderBinding\.stop_spec"):
        classify_stop(
            _msg({"model_provider": "cohere", "finish_reason": "stop"}), stops=model_catalog.stops
        )
