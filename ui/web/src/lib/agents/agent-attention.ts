import type { AgentRow } from "../contracts/types";

// meiva:note
// A pending question has priority. A manual mark shares the unread display but only an
// explicit open clears it. The reading scope immediately hides ordinary unseen deliveries.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
export type AgentAttention = "question" | "unread" | "manual_unread";

export const ATTENTION_LABEL_KEY = {
  question: "statusPendingQuestion",
  unread: "statusUnread",
  manual_unread: "statusManualUnread",
} as const satisfies Record<AgentAttention, string>;

export function agentAttention(
  agent: Pick<AgentRow, "has_pending_question" | "has_unread_user_messages" | "manual_unread_revision">,
  reading: boolean,
): AgentAttention | null {
  if (agent.has_pending_question) return "question";
  if (agent.manual_unread_revision != null) return "manual_unread";
  if (agent.has_unread_user_messages && !reading) return "unread";
  return null;
}
