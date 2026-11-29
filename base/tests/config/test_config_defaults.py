from __future__ import annotations

import pytest


def test_llm_model_code_default_is_deepseek_flash() -> None:
    from base.config.domains.lm import LmSettings

    assert LmSettings.model_fields["llm_model"].default == "deepseek-flash"


@pytest.mark.parametrize(
    ("field", "default"),
    [
        ("understand_text_model", "deepseek-flash"),
        ("understand_image_model", "deepseek-flash"),
        ("understand_pdf_model", "gemini-3.8-flash"),
        ("understand_audio_model", "gemini-3.8-flash"),
        ("understand_video_model", "gemini-3.8-flash"),
    ],
)
def test_each_understand_content_type_has_its_code_default_model(field: str, default: str) -> None:
    from base.config.domains.lm import LmSettings

    assert LmSettings.model_fields[field].default == default


def test_gateway_session_ttl_defaults_to_one_day() -> None:
    from base.config.domains.gateway import GatewaySettings

    assert GatewaySettings().session_ttl_seconds == 24 * 3600


def test_timeline_compact_history_config_contract() -> None:
    from base.config import field_alias_map
    from base.config.domains.gateway import GatewaySettings

    field = GatewaySettings.model_fields["timeline_compact_history"]
    extra = field.json_schema_extra

    assert GatewaySettings().timeline_compact_history == 1
    assert field_alias_map()["timeline_compact_history"] == "MEIVA_TIMELINE_COMPACT_HISTORY"
    assert isinstance(extra, dict)
    assert extra["restart_required"] == "gateway"
    assert extra["writable"] is True
    assert extra["scope"] == "cluster-pinned"
    assert extra["per_agent"] is False
    assert field.description == (
        "Number of compact-history segments the timeline may load backward: "
        "0 disables compact history, -1 allows all retained segments, and N "
        "allows the newest N segments."
    )


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "-inf", True, False])
def test_runtime_cache_ttl_rejects_invalid_values(value: object) -> None:
    from pydantic import ValidationError

    from base.config.domains.daemon.settings import DaemonSettings

    for alias in (
        "MEIVA_HOST_AGENT_IDLE_TTL_SECONDS",
        "MEIVA_HOST_EXTERNAL_HARNESS_IDLE_TTL_SECONDS",
    ):
        with pytest.raises(ValidationError, match=alias):
            DaemonSettings.model_validate({alias: value})


def test_runtime_cache_ttl_accepts_zero_and_reads_the_external_setting() -> None:
    from base.config.domains.daemon.settings import DaemonSettings

    settings = DaemonSettings.model_validate(
        {
            "MEIVA_HOST_AGENT_IDLE_TTL_SECONDS": "0",
            "MEIVA_HOST_EXTERNAL_HARNESS_IDLE_TTL_SECONDS": "1800.5",
        }
    )

    assert settings.host_agent_idle_ttl_seconds == 0.0
    assert settings.host_external_harness_idle_ttl_seconds == 1800.5
