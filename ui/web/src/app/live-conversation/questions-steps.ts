import type { QueryClient } from "@tanstack/react-query";

import type { AgentStepsSnapshot, QuestionDisplay } from "@/lib/contracts/types";
import type { LiveChatFrame } from "@/lib/transport/host/live";

export function questionsQueryKey(scope: string | undefined) {
  return ["live-questions", scope] as const;
}

export function stepsQueryKey(scope: string | undefined) {
  return ["live-steps", scope] as const;
}

// meiva:note
// Reads the questions or the steps again when the page holds others than `frame` names. A read
// already in flight may have been answered before the change, so it is replaced.
export function refreshStaleQuestionsSteps(
  queryClient: QueryClient,
  scope: string | undefined,
  frame: Extract<LiveChatFrame, { type: "questions_steps" }>,
): void {
  const questions = queryClient.getQueryData<QuestionDisplay[]>(questionsQueryKey(scope));
  const ids = questions?.map((question) => question.id).sort((a, b) => a - b);
  if (ids?.join() !== frame.open_question_ids.join()) {
    void queryClient.refetchQueries({ queryKey: questionsQueryKey(scope), exact: true });
  }
  const steps = queryClient.getQueryData<AgentStepsSnapshot>(stepsQueryKey(scope));
  if (steps?.updated_at !== frame.steps_updated_at) {
    void queryClient.refetchQueries({ queryKey: stepsQueryKey(scope), exact: true });
  }
}
