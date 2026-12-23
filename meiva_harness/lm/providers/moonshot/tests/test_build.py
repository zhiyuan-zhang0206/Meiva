from langchain_moonshot import ChatMoonshot

from meiva_harness.lm.provider_api import BuildContext, ProviderKeys
from meiva_harness.lm.providers.moonshot.provider import PROVIDER, build


def _context(model: str, effort: str) -> BuildContext:
    return BuildContext(
        model=model,
        spec=PROVIDER.models[model],
        thinking=None,
        resolved_effort=effort,
        disable_streaming=False,
        timeout=None,
        thinking_budget_tokens=0,
        keys=ProviderKeys({"MOONSHOT_API_KEY": "test-not-a-real-key"}),
    )


def test_graded_effort_rides_top_level_reasoning_effort() -> None:
    llm = build(_context("kimi-k3.1-pro", "low"))

    assert isinstance(llm, ChatMoonshot)
    assert llm.extra_body == {"reasoning_effort": "low"}
