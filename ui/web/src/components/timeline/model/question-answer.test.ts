import { describe, expect, it } from "vitest";

import cases from "../../../../../../base/api_contracts/tests/fixtures/question_answer_cases.json";
import { parseQuestionAnswer } from "./question-answer";

describe("parseQuestionAnswer", () => {
  it.each(cases)("reads back what the Host wrote: $name", ({ payload, questions }) => {
    expect(parseQuestionAnswer(payload)).toEqual(questions);
  });

  it.each([
    ["free text", "Ship it on Monday."],
    ["an unknown reply", 'Re: question #1 "Ship it?"\n\nThis is free chat.'],
    ["text before the first question", 'Note\n\nRe: question #1 "Ship it?"\n\nAnswer: yes'],
    ["a choice without a selection line", 'Re: question #1 "Ship it?"\n\nOptions:\n1. Yes\n2. No'],
    ["a selection outside the options", 'Re: question #1 "Ship it?"\n\nOptions:\n1. Yes\n2. No\n\nSelected: 3'],
    ["a numbered list in a description", 'Re: question #1 "Ship it?"\n\nOptions:\n1. Yes — steps:\n2. tag\n2. No\n\nSelected: 2'],
    ["text after a skip", 'Re: question #1 "Ship it?"\n\nSkipped by the user. Or not.'],
    ["nothing", ""],
  ])("refuses %s instead of guessing", (_name, payload) => {
    expect(parseQuestionAnswer(payload)).toBeNull();
  });
});
