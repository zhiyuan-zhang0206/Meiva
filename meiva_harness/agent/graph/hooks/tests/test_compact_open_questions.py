# meiva:note
# The wind-down reminder before a compaction lists the agent's unanswered questions, with the fact that
# they carry over and the entry that closes one; with none open it is the reminder it always was.

from __future__ import annotations

from datetime import UTC, datetime

from langchain_core.messages import AnyMessage, BaseMessage, HumanMessage, SystemMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.values import OpenQuestion, QuestionType, TextQuestion
from base.host.boundary.json_values import is_object_list
from base.host.env.agent_slices import AgentSlices
from base.host.env.tests.configuration import defaults
from base.paths import meiva_home
from meiva.support.context.extensions import EMPTY
from meiva_harness.agent.graph.hooks.compact import compact_reminder_update
from meiva_harness.agent.state import AgentState
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import with_compact_tuning

_MODEL = "deepseek-flash"
_NOW = datetime(2026, 10, 1, tzinfo=UTC)
_TINY = 1e-6


def _agent() -> AgentSlices:
    return AgentSlices.resolve({"llm_model": _MODEL}, default_reader=defaults())


def _state() -> AgentState:
    messages: list[AnyMessage] = [
        SystemMessage(content="<sys>"),
        *(HumanMessage(content="x" * 1000, id=f"h{i}") for i in range(5)),
    ]
    return AgentState(messages=messages)


def _reminder(questions: list[OpenQuestion]) -> str:
    update = compact_reminder_update(
        _state(),
        _agent(),
        catalog=with_compact_tuning(build_model_catalog(home=meiva_home()), soft=_TINY),
        extensions=EMPTY,
        open_questions=questions,
        now=_NOW,
        inputs=TimestampPolicy.off(),
    )
    assert update is not None
    messages = update["messages"]
    assert is_object_list(messages)
    [note] = messages
    assert isinstance(note, BaseMessage)
    return str(note.content)


def _q(question_id: int, title: str) -> OpenQuestion:
    return OpenQuestion(
        id=question_id, title=title, content=None, question=TextQuestion(type=QuestionType.TEXT)
    )


def test_the_reminder_lists_the_unanswered_questions() -> None:
    text = _reminder([_q(41, "Which database?"), _q(44, "Ship v2 now?")])
    assert (
        'Questions you asked the user that are still unanswered: #41 "Which database?", '
        '#44 "Ship v2 now?".'
    ) in text
    assert "They stay open across compaction and are shown to you again afterwards." in text
    assert "meiva.ui.close_question(id) closes one." in text
    assert "Close any" not in text


def test_the_reminder_without_open_questions_has_no_question_section() -> None:
    assert "unanswered" not in _reminder([])
