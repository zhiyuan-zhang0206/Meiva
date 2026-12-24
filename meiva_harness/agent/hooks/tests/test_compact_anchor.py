import pytest
from langchain_core.messages import AIMessage, HumanMessage

from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from meiva_harness.agent.hooks.compact_anchor import closing_request_of
from meiva_harness.lm.usage_reading import reading_kwargs


@pytest.mark.parametrize(("tokens_in", "anchored"), [(900, 900), (None, None)])
def test_only_a_readable_count_anchors_the_closed_segment(
    tokens_in: int | None, anchored: int | None
) -> None:
    reading = Unpriced("bad_usage", "negative") if tokens_in is None else UsageReading(tokens_in, 1)
    summary = AIMessage(content="summary", additional_kwargs=reading_kwargs(reading))

    closing = closing_request_of(summary, HumanMessage(content="compact"))

    assert (None if closing is None else closing.input_tokens) == anchored
