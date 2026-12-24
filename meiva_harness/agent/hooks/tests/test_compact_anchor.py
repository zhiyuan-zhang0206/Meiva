import pytest
from langchain_core.messages import AIMessage, HumanMessage, UsageMetadata

from meiva_harness.agent.hooks.compact_anchor import closing_request_of


@pytest.mark.parametrize(("tokens_in", "anchored"), [(900, 900), (-900, None), (0, None)])
def test_only_a_readable_count_anchors_the_closed_segment(
    tokens_in: int, anchored: int | None
) -> None:
    usage = UsageMetadata(input_tokens=tokens_in, output_tokens=0, total_tokens=tokens_in)
    summary = AIMessage(content="summary", usage_metadata=usage)

    closing = closing_request_of(summary, HumanMessage(content="compact"))

    assert (None if closing is None else closing.input_tokens) == anchored
