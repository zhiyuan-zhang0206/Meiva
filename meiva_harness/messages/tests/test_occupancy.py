import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from base.lm.pricing import Unpriced
from base.lm.usage.reading import UsageReading
from meiva_harness.lm.usage_reading import reading_kwargs
from meiva_harness.messages.occupancy import context_occupancy, last_input_tokens
from meiva_harness.messages.token_estimate import estimate_message_tokens


def _reply(tokens_in: int | None) -> AIMessage:
    if tokens_in is None:
        return AIMessage(content="reply")
    reading = UsageReading(tokens_in, 9) if tokens_in > 0 else Unpriced("bad_usage", "negative")
    return AIMessage(content="reply", additional_kwargs=reading_kwargs(reading))


_RESULT = HumanMessage(content="\u4e2d" * 1_000)


def test_the_newest_reading_is_the_occupancy() -> None:
    messages = [SystemMessage(content="sys"), _reply(100), _RESULT, _reply(250), _RESULT]
    assert last_input_tokens(messages) == context_occupancy(messages) == 250


@pytest.mark.parametrize("missing", [None, -9])
def test_a_reply_without_a_reading_adds_what_came_since_the_last_one(missing: int | None) -> None:
    messages: list[BaseMessage] = [_reply(100), _RESULT]
    for _ in range(3):
        messages += [_reply(missing), _RESULT]
    added = sum(map(estimate_message_tokens, messages[1:-2]))
    assert last_input_tokens(messages) == 100 + 9 + round(added)
    assert added > 2_800


def test_a_window_without_any_reading_is_estimated_whole() -> None:
    messages = [SystemMessage(content="sys"), _RESULT, _reply(None)]
    assert last_input_tokens(messages) is None
    assert context_occupancy(messages) == round(sum(map(estimate_message_tokens, messages)))
