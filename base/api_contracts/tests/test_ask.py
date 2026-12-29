import pytest

from base.api_contracts.conversation.questions.ask import AnswerQuestions, QuestionResult


def test_question_result_skip_flag_is_refused_and_id_only_skips() -> None:
    with pytest.raises(ValueError, match="skip"):
        _ = QuestionResult.model_validate({"id": 1, "skip": True})
    result = QuestionResult.model_validate({"id": 1})
    assert result.answer is None and result.reply is None
    with pytest.raises(ValueError, match="at most one"):
        _ = AnswerQuestions.model_validate(
            {
                "expected_ids": [1],
                "results": [
                    {"id": 1, "answer": {"text": "yes"}, "reply": "yes"},
                ],
            }
        )
