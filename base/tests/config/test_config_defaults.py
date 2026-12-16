from __future__ import annotations

import pytest


def test_agent_model_is_not_a_cluster_setting() -> None:
    from base.config.domains.lm import LmSettings

    assert "llm_model" not in LmSettings.model_fields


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
