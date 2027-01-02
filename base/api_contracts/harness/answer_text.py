# meiva:link meiva_builtins/features/fleet/docs/questions.md

from base.api_contracts.harness.question import (
    OpenQuestion,
    QuestionAnswer,
    QuestionSpec,
    TextQuestion,
    numbered_options,
    validate_answer,
)


# meiva:note
# Build a readable projection with every numbered reference preserved.
def answer_reply(question: QuestionSpec, answer: QuestionAnswer) -> str:
    answer = validate_answer(question, answer)
    if isinstance(question, TextQuestion):
        lines = [f"Answer: {answer.text}"]
    else:
        selected = [str(i) for i, o in enumerate(question.options, 1) if o.id in answer.option_ids]
        lines = [
            "Options:",
            numbered_options(question),
            "",
            f"Selected: {', '.join(selected) or 'none'}",
        ]
    if answer.comment is not None:
        lines.append(f"Comment: {answer.comment}")
    return "\n".join(lines)


# meiva:note
# The one text of a settled question, for the Agent and for the conversation; None is a skip. The
# blocks of one submission are joined by a blank line, and the Web reads them back into the
# user's answer card, so a change here changes the shared cases and that reader too.
# meiva:link ui/web/src/components/timeline/model/question-answer.ts
def answer_block(question: OpenQuestion, answer: QuestionAnswer | None) -> str:
    reply = "Skipped by the user." if answer is None else answer_reply(question.question, answer)
    return f'Re: question #{question.id} "{question.title}"\n\n{reply}'
