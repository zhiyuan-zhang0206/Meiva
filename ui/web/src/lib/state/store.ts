"use client";

import { create } from "zustand";
import type { ConversationAddress } from "../contracts/types";

import {
  onlyOpen,
  withDraft,
  withoutQuestions,
  type QuestionDraft,
  type QuestionDrafts,
} from "./question-drafts-plan";

// Single dismiss timer for the toast slot (see showToast).
const toastState: { timer: ReturnType<typeof setTimeout> | null } = { timer: null };

// =============================================================
// UI Slice
// =============================================================

interface UISlice {
  // meiva:note
  // The center pane shows either the selected conversation or the New Agent view, never both:
  // `openNewAgent` drops the selection and `setActiveId` (any value, null included) leaves New
  // Agent, so `creatingAgent` implies `activeId === null`.
  // meiva:link ui/web/src/docs/frontend-state/navigation-history.md
  /** Currently selected agent/thread ID */
  activeId: ConversationAddress | null;
  setActiveId: (id: ConversationAddress | null) => void;

  /** Whether the center pane shows the New Agent creation view. */
  creatingAgent: boolean;
  openNewAgent: () => void;

  /** Monotonic token — value change steals focus to the composer textarea */
  composerFocusToken: number;
  focusComposer: () => void;

  showHiddenLiveAgents: boolean;
  setShowHiddenLiveAgents: (show: boolean) => void;

  /** Mobile sidebar drawer toggle */
  mobileSidebarOpen: boolean;
  setMobileSidebarOpen: (open: boolean) => void;

  /** Inspector aggregate window. Session-scoped selection for the panel's
   *  cost and activity reads; null = all time. */
  inspectorHours: number | null;
  setInspectorHours: (hours: number | null) => void;

  /** toast message — when non-null, shows in the bottom-right; auto-clears after 3s */
  toast: string | null;
  toastAction?: { label: string; run: () => void };
  showToast: (msg: string, action?: { label: string; run: () => void }) => void;

  /** Search query for filtering agents in the sidebar by label / ID. */
  searchQuery: string;
  setSearchQuery: (q: string) => void;

  settingsModal: SettingsModalState;
  openSettingsModal: (target?: { anchor?: string; scheduleId?: number | null }) => void;
  closeSettingsModal: () => void;
  toggleSettingsModal: () => void;

  // meiva:note
  // The question panel's disclosure state and answer drafts survive agent switches in this tab.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/questions.md
  questionPanelCollapsed: Readonly<Record<string | number, boolean | undefined>>;
  toggleQuestionPanel: (agentId: string | number) => void;
  questionDrafts: QuestionDrafts;
  setQuestionDraft: (agentId: string | number, questionId: number, draft: QuestionDraft) => void;
  clearQuestionDrafts: (agentId: string | number, questionIds: readonly number[]) => void;
  pruneQuestionDrafts: (agentId: string | number, openIds: readonly number[]) => void;
}

// =============================================================
// Combined Store
// =============================================================

export type InspectorActivitySection = "schedules" | "shells" | "subagents";

export interface SettingsModalState {
  open: boolean;
  anchor: string;
  scheduleId: number | null;
}

export type Store = UISlice;

export const useStore = create<Store>()((set) => ({
  // -- UI defaults --
  activeId: null,
  setActiveId: (id) => set((s) => (
    s.activeId === id && !s.creatingAgent ? s : { activeId: id, creatingAgent: false }
  )),

  creatingAgent: false,
  openNewAgent: () => set((s) => (s.creatingAgent ? s : { activeId: null, creatingAgent: true })),

  composerFocusToken: 0,
  focusComposer: () => set((s) => ({ composerFocusToken: s.composerFocusToken + 1 })),

  showHiddenLiveAgents: false,
  setShowHiddenLiveAgents: (show) => set({ showHiddenLiveAgents: show }),

  mobileSidebarOpen: false,
  setMobileSidebarOpen: (open) => set({ mobileSidebarOpen: open }),

  inspectorHours: 24,
  setInspectorHours: (hours) => set({ inspectorHours: hours }),

  toast: null,
  showToast: (msg, action) => {
    set({ toast: msg, toastAction: action });
    // One 3s dismiss timer at a time — a burst of toasts must not let an
    // older timer clear the newer message early (the old code leaked a
    // timer per toast and the first one fired whenever).
    if (toastState.timer !== null) clearTimeout(toastState.timer);
    toastState.timer = setTimeout(() => {
      toastState.timer = null;
      set({ toast: null, toastAction: undefined });
    }, action ? 10_000 : 3000);
  },


  searchQuery: "",
  setSearchQuery: (q) => set({ searchQuery: q }),

  settingsModal: { open: false, anchor: "config", scheduleId: null },
  openSettingsModal: (target) =>
    set({
      settingsModal: {
        open: true,
        anchor: target?.anchor && target.anchor.length > 0 ? target.anchor : "config",
        scheduleId: target?.scheduleId ?? null,
      },
      mobileSidebarOpen: false,
    }),
  closeSettingsModal: () =>
    set((s) => ({
      settingsModal: {
        open: false,
        anchor: s.settingsModal.anchor,
        scheduleId: null,
      },
    })),
  toggleSettingsModal: () =>
    set((s) =>
      s.settingsModal.open
        ? { settingsModal: { open: false, anchor: s.settingsModal.anchor, scheduleId: null } }
        : {
            settingsModal: { open: true, anchor: "config", scheduleId: null },
            mobileSidebarOpen: false,
          },
    ),

  questionPanelCollapsed: {},
  toggleQuestionPanel: (agentId) =>
    set((s) => ({ questionPanelCollapsed: { ...s.questionPanelCollapsed, [agentId]: !s.questionPanelCollapsed[agentId] } })),
  questionDrafts: {},
  setQuestionDraft: (agentId, questionId, draft) =>
    set((s) => ({ questionDrafts: withDraft(s.questionDrafts, agentId, questionId, draft) })),
  clearQuestionDrafts: (agentId, questionIds) =>
    set((s) => {
      const next = withoutQuestions(s.questionDrafts, agentId, questionIds);
      return next === s.questionDrafts ? s : { questionDrafts: next };
    }),
  pruneQuestionDrafts: (agentId, openIds) =>
    set((s) => {
      const next = onlyOpen(s.questionDrafts, agentId, openIds);
      return next === s.questionDrafts ? s : { questionDrafts: next };
    }),
}));
