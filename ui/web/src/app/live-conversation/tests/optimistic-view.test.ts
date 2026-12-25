import { describe, expect, it } from "vitest";

import type { AgentUuid, LiveChatViewState } from "@/lib/contracts/types";

import {
  addPendingChatView,
  EMPTY_OPTIMISTIC_CHAT_VIEW,
  projectRosterAgents,
  pruneSettledView,
  removePendingChatView,
  setReadingAgent,
  settlePendingChatView,
  type OptimisticChatViewState,
} from "../optimistic-view";

const AGENT_A = "0190a000-0000-7000-8000-000000000001" as const;
const AGENT_B = "0190a000-0000-7000-8000-000000000002" as const;

function projectOne(
  agent: AgentUuid,
  chatView: LiveChatViewState,
  state: OptimisticChatViewState,
  activeReadingAgent: AgentUuid | null = state.readingAgent,
) {
  return projectRosterAgents(
    [{ agent, chat_view: chatView }],
    state,
    activeReadingAgent,
  )[0].chat_view;
}

const at = (seq: number) => ({ node: "mini", seq });
const upTo = (seq: number) => (applied: { readonly seq: number }) => applied.seq <= seq;

const base: LiveChatViewState = {
  hidden: false,
  unread: true,
  seen_seq: "5",
  manual_unread_revision: "4", has_open_question: false,
};

describe("optimistic-view", () => {
  it("holds each settled write over older rows until the rows include that write", () => {
    let state = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 1,
      agent: AGENT_A,
      change: { action: "set_chat_visibility", hidden: true },
    });
    state = addPendingChatView(state, { id: 2, agent: AGENT_A, change: { action: "mark_chat_unread" } });
    state = settlePendingChatView(
      state, 1, { hidden: true, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false }, at(1),
    );
    state = settlePendingChatView(
      state, 2, { hidden: true, unread: true, seen_seq: "5", manual_unread_revision: "7", has_open_question: false }, at(3),
    );
    const older: LiveChatViewState = {
      hidden: false, unread: false, seen_seq: "6", manual_unread_revision: null, has_open_question: false,
    };
    expect(projectOne(AGENT_A, older, state, null)).toEqual({
      ...older, hidden: true, unread: true, manual_unread_revision: "7",
    });
    // Rows up to the first write drop only it.
    expect(projectOne(AGENT_A, older, pruneSettledView(state, upTo(1)), null)).toEqual({
      ...older, unread: true, manual_unread_revision: "7",
    });
    expect(pruneSettledView(state, upTo(3)).settled.size).toBe(0);
  });

  it("suppresses out-of-order stale visibility settlements and preserves newer manual marks", () => {
    let state = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 1,
      agent: AGENT_A,
      change: { action: "set_chat_visibility", hidden: true },
    });
    state = addPendingChatView(state, {
      id: 2,
      agent: AGENT_A,
      change: { action: "set_chat_visibility", hidden: false },
    });
    // Newer write settles first.
    state = settlePendingChatView(state, 2, { ...base, hidden: false }, at(1));
    // Older write arrives late and must not overwrite hidden=false.
    state = settlePendingChatView(state, 1, { ...base, hidden: true }, at(2));
    expect(state.settled.get(AGENT_A)?.hidden?.value).toBe(false);

    // Clearing rev 4 must not hide a newer manual mark rev 5.
    let clearState = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 3,
      agent: AGENT_A,
      change: { action: "clear_chat_unread", observed_revision: "4" },
    });
    expect(
      projectOne(AGENT_A, { ...base, manual_unread_revision: "5", unread: true }, clearState),
    ).toEqual({ ...base, manual_unread_revision: "5", unread: true });

    clearState = settlePendingChatView(
      clearState,
      3,
      { ...base, manual_unread_revision: "5", unread: true },
      at(3),
    );
    expect(clearState.settled.size).toBe(0);
  });

  it("suppresses automatic unread while reading, never suppresses manual unread, and clears readingAgent on rollback", () => {
    const autoUnread: LiveChatViewState = {
      hidden: false,
      unread: true,
      seen_seq: "5",
      manual_unread_revision: null, has_open_question: false,
    };
    const manualUnread: LiveChatViewState = {
      hidden: false,
      unread: true,
      seen_seq: "5",
      manual_unread_revision: "2", has_open_question: false,
    };

    const reading = setReadingAgent(EMPTY_OPTIMISTIC_CHAT_VIEW, AGENT_A);
    expect(projectOne(AGENT_A, autoUnread, reading)).toEqual({ ...autoUnread, unread: false });
    expect(projectOne(AGENT_A, manualUnread, reading)).toEqual(manualUnread);

    // A pending mark_chat_unread stays visible even while reading the same agent.
    const withPendingMark = addPendingChatView(reading, {
      id: 1,
      agent: AGENT_A,
      change: { action: "mark_chat_unread" },
    });
    expect(projectOne(AGENT_A, { ...autoUnread, unread: false }, withPendingMark).unread).toBe(true);

    // When advance_chat_seen starts, switching readingAgent to AGENT_B does not flash AGENT_A back.
    const advancing = addPendingChatView(reading, {
      id: 2,
      agent: AGENT_A,
      change: { action: "advance_chat_seen", up_to_seq: "9" },
    });
    const switched = setReadingAgent(advancing, AGENT_B);
    expect(
      projectRosterAgents(
        [
          { agent: AGENT_A, chat_view: autoUnread },
          { agent: AGENT_B, chat_view: autoUnread },
        ],
        switched,
        AGENT_B,
      ).map((row) => row.chat_view.unread),
    ).toEqual([false, false]);

    // Removing a failed advance_chat_seen clears readingAgent for that agent.
    const rolledBack = removePendingChatView(advancing, 2, AGENT_A);
    expect(rolledBack.readingAgent).toBeNull();
    expect(projectOne(AGENT_A, autoUnread, rolledBack).unread).toBe(true);
  });

  it("keeps a newer manual mark over an older cleared one, and an answered question gone until covered", () => {
    let state = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 1,
      agent: AGENT_A,
      change: { action: "clear_chat_unread", observed_revision: "4" },
    });
    state = settlePendingChatView(
      state, 1, { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false }, at(1),
    );
    const newerManual = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "5", has_open_question: false };
    expect(projectOne(AGENT_A, newerManual, state, null)).toEqual(newerManual);

    const asking: LiveChatViewState = { ...base, has_open_question: true };
    let answered = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 2, agent: AGENT_A, change: { action: "answer_questions" },
    });
    answered = settlePendingChatView(answered, 2, null, at(2));
    expect(projectOne(AGENT_A, asking, answered, null)).toEqual(base);
    // A question in rows that include the answer was asked after it.
    expect(projectOne(AGENT_A, asking, pruneSettledView(answered, upTo(2)), null)).toEqual(asking);
  });
});
