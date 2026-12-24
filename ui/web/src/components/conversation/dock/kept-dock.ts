import { agentRecords, type AgentRecord } from "@/lib/state/agent-session";
import type { ActivitySection } from "@/lib/state/store";

export type DockTabId = "questions" | "steps" | ActivitySection | "pending";

const DOCK_TABS: Record<DockTabId, true> = {
  questions: true, steps: true, shells: true, descendants: true, schedules: true, pending: true,
};
const isDockTab = (value: unknown): value is DockTabId => typeof value === "string" && Object.hasOwn(DOCK_TABS, value);

// meiva:note
// How an Agent's dock stood, kept per Agent in the tab's session.
// meiva:link ui/web/src/docs/frontend-state/shared-context/questions.md
export interface KeptDock extends AgentRecord {
  readonly open: boolean;
  readonly tab: DockTabId | null;
  // meiva:note
  // A queued message opened it, so it closes once the queue drains.
  readonly forPending: boolean;
  // meiva:note
  // The reader closed the dock on Questions, so a later question does not open it.
  readonly questionsCollapsed: boolean;
  // meiva:note
  // The open questions the reader left behind: only another one opens the dock on return.
  readonly questions: readonly number[];
  readonly questionsFailed: boolean;
}

export const keptDocks = agentRecords<KeptDock>("meiva.dock.v1", (raw) => {
  const { open, tab, forPending, questionsCollapsed, questions, questionsFailed, savedAt } = raw;
  if (typeof open !== "boolean" || typeof forPending !== "boolean" || typeof questionsCollapsed !== "boolean") return null;
  if (typeof questionsFailed !== "boolean" || typeof savedAt !== "number") return null;
  if (tab !== null && !isDockTab(tab)) return null;
  if (!Array.isArray(questions) || !questions.every((id) => typeof id === "number")) return null;
  return { open, tab, forPending, questionsCollapsed, questions, questionsFailed, savedAt };
});
