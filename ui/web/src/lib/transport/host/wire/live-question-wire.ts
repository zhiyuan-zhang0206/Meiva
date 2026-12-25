import type { QuestionDisplay } from "@/lib/contracts/types";

import { validateOpenQuestionsFeed, validateQuestionsChanged } from "../wire-validators-generated.cjs";

export function readLiveQuestions(value: unknown): QuestionDisplay[] {
  if (!validateOpenQuestionsFeed(value) || value.open.length > 32 ||
      new Set(value.open.map((item) => item.id)).size !== value.open.length) {
    throw new Error("Invalid live questions.");
  }
  return value.open;
}

export function readQuestionsChanged(value: unknown): QuestionDisplay[] {
  if (!validateQuestionsChanged(value) || value.open.length > 32 ||
      new Set(value.open.map((item) => item.id)).size !== value.open.length) {
    throw new Error("Invalid live questions.");
  }
  return value.open;
}
