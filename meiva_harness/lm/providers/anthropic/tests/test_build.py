from dataclasses import replace

import pytest

from base.api_contracts.harness.model.model_catalog import ModelSpec
from meiva_harness.lm.compat.anthropic_thinking import ThinkingTokensChatAnthropic
from meiva_harness.lm.provider_api import BuildContext, ProviderKeys, ThinkingConfig
from meiva_harness.lm.providers.anthropic.provider import PROVIDER, build


def _context(
    model: str,
    *,
    effort: str = "",
    thinking: ThinkingConfig | None = None,
    budget: int = 0,
    spec: ModelSpec | None = None,
    disable_streaming: bool = False,
    keys: ProviderKeys | None = None,
) -> BuildContext:
    return BuildContext(
        model=model,
        spec=spec if spec is not None else PROVIDER.models[model],
        thinking=thinking,
        resolved_effort=effort,
        disable_streaming=disable_streaming,
        timeout=None,
        thinking_budget_tokens=budget,
        keys=keys
        if keys is not None
        else ProviderKeys({"ANTHROPIC_API_KEY": "test-not-a-real-key"}),
    )


def _built(context: BuildContext) -> ThinkingTokensChatAnthropic:
    llm = build(context)
    assert isinstance(llm, ThinkingTokensChatAnthropic)
    return llm


def test_an_adaptive_model_asks_for_summarized_thinking_and_caches() -> None:
    llm = _built(_context("claude-sonnet-5"))

    assert llm.thinking == {"type": "adaptive", "display": "summarized"}
    assert llm.model_kwargs == {"cache_control": {"type": "ephemeral"}}
    assert llm.effort is None
    assert llm.betas is None


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_effort_rides_the_effort_field(effort: str) -> None:
    llm = _built(_context("claude-sonnet-5", effort=effort))

    assert llm.effort == effort


def test_disabled_thinking_skips_effort_and_keeps_the_disable() -> None:
    llm = _built(_context("claude-sonnet-5", effort="high", thinking={"type": "disabled"}))

    assert llm.thinking == {"type": "disabled"}
    assert llm.effort is None


def test_an_extended_thinking_only_model_maps_its_budget_onto_thinking() -> None:
    llm = _built(_context("claude-haiku-4-5-20251001", budget=2048))

    assert llm.thinking == {"type": "enabled", "budget_tokens": 2048}
    assert llm.effort is None


def test_a_fast_service_declares_its_beta_and_speed() -> None:
    spec = replace(PROVIDER.models["claude-opus-5"], fast_of="claude-opus-5")
    llm = _built(_context("claude-opus-5-fast", spec=spec))

    assert llm.betas == ["fast-mode-2026-02-01"]
    assert llm.model_kwargs == {"cache_control": {"type": "ephemeral"}, "speed": "fast"}


def test_streaming_can_be_disabled() -> None:
    assert _built(_context("claude-sonnet-5", disable_streaming=True)).disable_streaming is True


def test_anthropic_workspace_id_header_injected() -> None:
    keys = ProviderKeys(
        {
            "ANTHROPIC_API_KEY": "test-key",
            "ANTHROPIC_WORKSPACE_ID": "wrkspc_test123",
        }
    )
    llm = _built(_context("claude-sonnet-5", keys=keys))
    assert llm.default_headers == {"anthropic-workspace-id": "wrkspc_test123"}


def test_anthropic_custom_headers_injected() -> None:
    keys = ProviderKeys(
        {
            "ANTHROPIC_API_KEY": "test-key",
            "ANTHROPIC_CUSTOM_HEADERS": "x-foo: bar\nanthropic-workspace-id: wrkspc_custom",
        }
    )
    llm = _built(_context("claude-sonnet-5", keys=keys))
    assert llm.default_headers == {
        "x-foo": "bar",
        "anthropic-workspace-id": "wrkspc_custom",
    }


def test_anthropic_workspace_id_overrides_custom_headers() -> None:
    keys = ProviderKeys(
        {
            "ANTHROPIC_API_KEY": "test-key",
            "ANTHROPIC_CUSTOM_HEADERS": "anthropic-workspace-id: old_wrkspc\nx-baz: qux",
            "ANTHROPIC_WORKSPACE_ID": "wrkspc_new",
        }
    )
    llm = _built(_context("claude-sonnet-5", keys=keys))
    assert llm.default_headers == {
        "anthropic-workspace-id": "wrkspc_new",
        "x-baz": "qux",
    }


def test_build_provides_image_downscaler() -> None:
    llm = _built(_context("claude-sonnet-5"))
    assert llm._image_downscaler is not None


def test_downscale_image_data_uri() -> None:
    import base64
    import io

    from PIL import Image

    from meiva_harness.lm.providers.anthropic.provider import downscale_image_data_uri

    small_img = Image.new("RGB", (100, 100), color="red")
    buf = io.BytesIO()
    small_img.save(buf, format="PNG")
    small_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    small_url = f"data:image/png;base64,{small_b64}"
    assert downscale_image_data_uri(small_url, max_px=3000) == small_url

    large_img = Image.new("RGB", (3200, 1600), color="blue")
    buf = io.BytesIO()
    large_img.save(buf, format="PNG")
    large_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    large_url = f"data:image/png;base64,{large_b64}"

    downscaled_url = downscale_image_data_uri(large_url, max_px=3000)
    assert downscaled_url != large_url
    out_b64 = downscaled_url.split(";base64,", 1)[1]
    with Image.open(io.BytesIO(base64.b64decode(out_b64))) as resized:
        assert max(resized.size) <= 3000
