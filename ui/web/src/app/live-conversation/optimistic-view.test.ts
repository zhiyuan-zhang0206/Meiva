import { describe, expect, it } from "vitest";

import type { AgentUuid, LiveChatViewState } from "@/lib/contracts/types";

import {
  addPendingChatView,
  EMPTY_OPTIMISTIC_CHAT_VIEW,
  projectRosterAgents,
  pruneSettledRoster,
  removePendingChatView,
  setReadingAgent,
  settlePendingChatView,
  type OptimisticChatViewState,
} from "./optimistic-view";

const AGENT_A = "0190a000-0000-7000-8000-000000000001" as const;
const AGENT_B = "0190a000-0000-7000-8000-000000000002" as const;

function projectOne(
  agent: AgentUuid,
  chatView: LiveChatViewState,
  state: OptimisticChatViewState,
  activeReadingAgent: AgentUuid | null = state.readingAgent,
  pollStartedAtSeq?: number,
) {
  return projectRosterAgents(
    [{ agent, chat_view: chatView }],
    state,
    activeReadingAgent,
    pollStartedAtSeq,
  )[0].chat_view;
}

const base: LiveChatViewState = {
  hidden: false,
  unread: true,
  seen_seq: "5",
  manual_unread_revision: "4", has_open_question: false,
};

describe("optimistic-view", () => {
  it("keeps settled seen_seq and clearedManualRevision when an unrelated field updates first", () => {
    let state = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 1,
      agent: AGENT_A,
      change: { action: "clear_chat_unread", observed_revision: "4" },
    });
    state = addPendingChatView(state, {
      id: 2,
      agent: AGENT_A,
      change: { action: "advance_chat_seen", up_to_seq: "11" },
    });
    state = settlePendingChatView(
      state,
      1,
      { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: null, has_open_question: false },
      1,
    );
    state = settlePendingChatView(
      state,
      2,
      { hidden: false, unread: false, seen_seq: "11", manual_unread_revision: null, has_open_question: false },
      2,
    );

    // Unrelated field `hidden` flipped while `seen_seq` and `manual_unread_revision` remain stale.
    const partialServer: LiveChatViewState = {
      hidden: true,
      unread: true,
      seen_seq: "5",
      manual_unread_revision: "4", has_open_question: false,
    };
    const projected = projectOne(AGENT_A, partialServer, state, null, 0);
    expect(projected).toEqual({
      hidden: true,
      unread: false,
      seen_seq: "11",
      manual_unread_revision: null, has_open_question: false,
    });

    // Once manual_unread_revision clears, only seenSeqAtLeast remains until seen_seq >= 11.
    const afterManualConverged = pruneSettledRoster(
      state,
      [{ agent: AGENT_A, chat_view: { hidden: true, unread: true, seen_seq: "5", manual_unread_revision: null, has_open_question: false } }],
      2,
    );
    expect(afterManualConverged.settled.get(AGENT_A)?.clearedManualRevision).toBeUndefined();
    expect(afterManualConverged.settled.get(AGENT_A)?.seenSeqAtLeast?.value).toBe("11");

    // Once seen_seq reaches 11 (or beyond), the entire override is pruned.
    expect(
      pruneSettledRoster(
        afterManualConverged,
        [{ agent: AGENT_A, chat_view: { hidden: true, unread: false, seen_seq: "11", manual_unread_revision: null, has_open_question: false } }],
        2,
      ).settled.size,
    ).toBe(0);
  });

  it("preserves hidden and markedUnread across stale pre-settle polls even when unrelated fields change", () => {
    let state = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 1,
      agent: AGENT_A,
      change: { action: "set_chat_visibility", hidden: true },
    });
    state = addPendingChatView(state, {
      id: 2,
      agent: AGENT_A,
      change: { action: "mark_chat_unread" },
    });
    state = settlePendingChatView(
      state,
      1,
      { hidden: true, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false },
      1,
    );
    state = settlePendingChatView(
      state,
      2,
      { hidden: true, unread: true, seen_seq: "5", manual_unread_revision: "7", has_open_question: false },
      2,
    );

    // Pre-settle poll (startedAtSeq = 0) with seen_seq changed from 5 to 6.
    const stalePoll: LiveChatViewState = {
      hidden: false,
      unread: false,
      seen_seq: "6",
      manual_unread_revision: null, has_open_question: false,
    };
    expect(projectOne(AGENT_A, stalePoll, state, null, 0)).toEqual({
      hidden: true,
      unread: true,
      seen_seq: "6",
      manual_unread_revision: "7", has_open_question: false,
    });

    // Post-settle poll (startedAtSeq = 2) returning a genuinely newer server state converges.
    const newerPoll: LiveChatViewState = {
      hidden: false,
      unread: false,
      seen_seq: "6",
      manual_unread_revision: null, has_open_question: false,
    };
    expect(pruneSettledRoster(state, [{ agent: AGENT_A, chat_view: newerPoll }], 2).settled.size).toBe(0);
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
    state = settlePendingChatView(state, 2, { ...base, hidden: false }, 1);
    // Older write arrives late and must not overwrite hidden=false.
    state = settlePendingChatView(state, 1, { ...base, hidden: true }, 2);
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
      3,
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

  it("drops confirmedUnread=false from clearedManualRevision only after server converges past observed revision", () => {
    let state = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 1,
      agent: AGENT_A,
      change: { action: "clear_chat_unread", observed_revision: "4" },
    });
    state = settlePendingChatView(
      state,
      1,
      { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false },
      1,
    );
    expect(projectOne(AGENT_A, { ...base, hidden: true }, state, null, 0)).toEqual({
      hidden: true,
      unread: false,
      seen_seq: "5",
      manual_unread_revision: null, has_open_question: false,
    });
    // Newer manual mark rev 5 supersedes cleared rev 4.
    const newerManual = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "5", has_open_question: false };
    expect(projectOne(AGENT_A, newerManual, state, null, 1)).toEqual(newerManual);
  });

  it("keeps an answered question gone until a read started after the answer was accepted", () => {
    const asking: LiveChatViewState = { ...base, has_open_question: true };
    let state = addPendingChatView(EMPTY_OPTIMISTIC_CHAT_VIEW, {
      id: 1,
      agent: AGENT_A,
      change: { action: "answer_questions" },
    });
    state = settlePendingChatView(state, 1, null, 2);

    expect(projectOne(AGENT_A, asking, state, null, 1)).toEqual(base);
    // A later read that still has one was asked after the answer.
    expect(projectOne(AGENT_A, asking, state, null, 2)).toEqual(asking);
  });
});
