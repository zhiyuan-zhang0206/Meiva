import pytest
from google.genai import types
from langchain_core.messages import HumanMessage

from base.host.boundary.json_values import is_object_dict
from meiva_harness.lm.provider_api import BuildContext, ProviderKeys
from meiva_harness.lm.providers.google.provider import PROVIDER, build_gemini
from meiva_harness.lm.providers.google.tests.gemini_server import GeminiServer


@pytest.mark.parametrize("model", sorted(PROVIDER.models))
def test_request_has_no_sampling_parameters(model: str, gemini_server: GeminiServer) -> None:
    ctx = BuildContext(
        model=model,
        spec=PROVIDER.models[model],
        thinking=None,
        resolved_effort="",
        disable_streaming=False,
        timeout=None,
        thinking_budget_tokens=0,
        keys=ProviderKeys({}),
        base_url=gemini_server.url,
    )
    gemini_server.answer(
        types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(role="model", parts=[types.Part(text="ok")]),
                    finish_reason=types.FinishReason.STOP,
                )
            ]
        )
    )
    llm = build_gemini(ctx, api_key="test-not-a-real-key")

    llm.invoke([HumanMessage(content="hi")])

    assert llm.temperature is None
    [request] = gemini_server.received
    config = request.body["generationConfig"]
    assert is_object_dict(config)
    assert config.keys().isdisjoint({"temperature", "topP", "topK"})


@pytest.mark.parametrize("model", ("gemini-3.5-flash", "gemini-3.7-flash"))
def test_deprecated_flash_models_are_superseded_by_3_8_flash(model: str) -> None:
    spec = PROVIDER.models[model]
    assert spec.spawnable is True
    assert spec.superseded_by == "gemini-3.8-flash"


# meiva:note
# gemini-4 emits no bytes before its first thought/content chunk and the
# google-genai SDK retries a 429/503 internally for ~31s with no bytes either,
# so the 30s shared TTFT floor turns a throttled-but-healthy request into a
# fatal stall.
# meiva:link meiva_harness/lm/providers/README.md
@pytest.mark.parametrize(
    "model",
    (
        "gemini-4-argon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-helium",
    ),
)
def test_gemini_4_argon_ttft_budget_clears_the_sdks_silent_retry_window(model: str) -> None:
    tuning = PROVIDER.models[model].tuning
    assert tuning is not None
    assert tuning.llm_stream_ttft_timeout_seconds == 90.0
