from meiva_harness.lm.compat.openai_reasoning import ReasoningContentChatModel
from meiva_harness.lm.provider_api import BuildContext, ProviderKeys, ThinkingConfig
from meiva_harness.lm.providers.alibaba.provider import DASHSCOPE_BASE_URL, PROVIDER, build


def _context(effort: str, thinking: ThinkingConfig | None = None) -> BuildContext:
    model = "qwen3.8-max"
    return BuildContext(
        model=model,
        spec=PROVIDER.models[model],
        thinking=thinking,
        resolved_effort=effort,
        disable_streaming=False,
        timeout=None,
        thinking_budget_tokens=0,
        keys=ProviderKeys({"DASHSCOPE_API_KEY": "test-not-a-real-key"}),
    )


def test_thinking_off_rides_extra_body() -> None:
    for context in (_context("none"), _context("", thinking={"type": "disabled"})):
        llm = build(context)
        assert isinstance(llm, ReasoningContentChatModel)
        assert llm.extra_body == {"enable_thinking": False}


def test_the_default_sends_no_extra_body() -> None:
    for effort in ("", "high"):
        llm = build(_context(effort))
        assert isinstance(llm, ReasoningContentChatModel)
        assert llm.extra_body is None


def test_the_build_dials_the_provider_base_url_constant() -> None:
    llm = build(_context(""))
    assert isinstance(llm, ReasoningContentChatModel)
    assert str(llm.openai_api_base) == DASHSCOPE_BASE_URL
