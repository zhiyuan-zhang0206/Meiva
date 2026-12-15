import type { QuestionDisplay } from "@/lib/contracts/types";

import { record } from "./wire-values";

function question(value: unknown): value is QuestionDisplay {
  if (!record(value) || typeof value.id !== "number" || !Number.isSafeInteger(value.id) || value.id < 1 || typeof value.title !== "string" ||
      (value.content !== null && typeof value.content !== "string") ||
      typeof value.created_at !== "string" || !Number.isFinite(Date.parse(value.created_at)) ||
      !record(value.question)) return false;
  const spec = value.question;
  if (spec.note_suggestion != null && typeof spec.note_suggestion !== "string") return false;
  if (spec.type === "text") return true;
  return (spec.type === "single_select" || spec.type === "multi_select") && spec.allow_other === false &&
    Array.isArray(spec.options) && spec.options.length > 0 && spec.options.length <= 20 &&
    spec.options.every((option: unknown) => record(option) && typeof option.id === "string" &&
      typeof option.label === "string" && (option.description == null || typeof option.description === "string"));
}

export function readLiveQuestions(value: unknown): QuestionDisplay[] {
  if (!record(value) || !Array.isArray(value.open) || !value.open.every(question) ||
      value.open.length > 32 || new Set(value.open.map((item) => item.id)).size !== value.open.length) {
    throw new Error("Invalid live questions.");
  }
  return value.open;
}
