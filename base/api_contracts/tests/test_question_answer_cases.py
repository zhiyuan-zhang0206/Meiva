"""Write and check the answer texts that the Web reads back into the user's answer card."""

import json
from pathlib import Path

from base.api_contracts.harness.values import (
    OpenQuestion,
    QuestionAnswer,
    TextQuestion,
    answer_block,
    parse_question,
)

_FIXTURE = Path(__file__).resolve().parent / "fixtures/question_answer_cases.json"

type Answered = tuple[OpenQuestion, QuestionAnswer | None]


def _text(number: int, title: str) -> OpenQuestion:
    return OpenQuestion(
        id=number, title=title, content=None, question=parse_question({"type": "text"})
    )


def _choice(
    number: int, title: str, *options: tuple[str, str | None], multiple: bool = False
) -> OpenQuestion:
    question = {
        "type": "multi_select" if multiple else "single_select",
        "options": [
            {"id": f"o{index}", "label": label, "description": description}
            for index, (label, description) in enumerate(options)
        ],
    }
    return OpenQuestion(id=number, title=title, content=None, question=parse_question(question))


_DEPLOY = _choice(
    11,
    "When should this deploy?",
    ("Deploy now", None),
    ("Wait for the review", "Safer; see [the plan](./reports/plan.md)"),
    ("Cancel it", "Nothing ships\n\n- the branch stays\n- the build is dropped"),
)
_SURFACES = _choice(
    12, 'Which "surfaces"\nchange?', ("Web", None), ("Desktop", None), ("CLI", None), multiple=True
)

_CASES: dict[str, tuple[Answered, ...]] = {
    "single choice with a comment": (
        (_DEPLOY, QuestionAnswer(option_ids=["o1"], comment="Review ends at noon.\n\nThen ship.")),
    ),
    "multiple choices": ((_SURFACES, QuestionAnswer(option_ids=["o0", "o2"])),),
    "a comment alone": ((_DEPLOY, QuestionAnswer(comment="Neither.\nSelected: 1 is wrong.")),),
    "text": (
        (_text(13, "What should it be called?"), QuestionAnswer(text="Harbor\n\n1. or Haven")),
    ),
    "skipped": ((_DEPLOY, None),),
    "one submission of several questions": (
        (_DEPLOY, QuestionAnswer(option_ids=["o2"])),
        (_SURFACES, QuestionAnswer(option_ids=["o1"], comment="Start small.\n\nThe rest follows.")),
        (_text(13, "What should it be called?"), QuestionAnswer(text="Harbor")),
        (_text(14, "Anything else?"), None),
    ),
}


def _reply(question: OpenQuestion, answer: QuestionAnswer | None) -> dict[str, object]:
    if answer is None:
        return {"kind": "skipped"}
    if isinstance(question.question, TextQuestion):
        return {"kind": "text", "text": answer.text}
    options = [
        {
            "label": option.label,
            "description": option.description,
            "selected": option.id in answer.option_ids,
        }
        for option in question.question.options
    ]
    return {"kind": "choice", "options": options, "comment": answer.comment}


def _rendered() -> str:
    cases = [
        {
            "name": name,
            "payload": "\n\n".join(answer_block(*item) for item in answered),
            "questions": [
                {"id": question.id, "title": question.title, "reply": _reply(question, answer)}
                for question, answer in answered
            ],
        }
        for name, answered in _CASES.items()
    ]
    return json.dumps(cases, indent=2, ensure_ascii=False) + "\n"


def test_the_web_reads_the_answer_texts_the_host_writes() -> None:
    assert _FIXTURE.read_text(encoding="utf-8") == _rendered()


if __name__ == "__main__":
    _ = _FIXTURE.write_text(_rendered(), encoding="utf-8")
