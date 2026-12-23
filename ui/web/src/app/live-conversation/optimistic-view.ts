import type { AgentUuid, LiveChatViewChange, LiveChatViewState } from "@/lib/contracts/types";

export interface SettledField<T> {
  readonly value: T;
  readonly mutationId: number;
  readonly settledAtSeq: number;
}

export interface SettledClearedManualRevision extends SettledField<string> {
  readonly confirmedUnread: boolean;
}

export interface SettledChatViewOverride {
  readonly hidden?: SettledField<boolean>;
  readonly seenSeqAtLeast?: SettledField<string>;
  readonly clearedManualRevision?: SettledClearedManualRevision;
  readonly markedUnread?: SettledField<string>;
  readonly answeredQuestions?: SettledField<true>;
}

// Answering is not a view write, but it changes the view the same way: the open question is gone.
export type OptimisticChatViewChange = LiveChatViewChange | { readonly action: "answer_questions" };

export interface PendingChatViewMutation {
  readonly id: number;
  readonly agent: AgentUuid;
  readonly change: OptimisticChatViewChange;
}

export interface OptimisticChatViewState {
  readonly pending: readonly PendingChatViewMutation[];
  readonly settled: ReadonlyMap<AgentUuid, SettledChatViewOverride>;
  readonly readingAgent: AgentUuid | null;
}

export const EMPTY_OPTIMISTIC_CHAT_VIEW: OptimisticChatViewState = {
  pending: [],
  settled: new Map(),
  readingAgent: null,
};

function maxSeq(left: string, right: string): string {
  return BigInt(left) >= BigInt(right) ? left : right;
}

export function addPendingChatView(
  state: OptimisticChatViewState,
  entry: PendingChatViewMutation,
): OptimisticChatViewState {
  return { ...state, pending: [...state.pending, entry] };
}

export function removePendingChatView(
  state: OptimisticChatViewState,
  id: number,
  clearReadingAgent?: AgentUuid,
): OptimisticChatViewState {
  const pending = state.pending.filter((entry) => entry.id !== id);
  const readingAgent = clearReadingAgent !== undefined && state.readingAgent === clearReadingAgent
    ? null
    : state.readingAgent;
  if (pending.length === state.pending.length && readingAgent === state.readingAgent) return state;
  return { ...state, pending, readingAgent };
}

export function setReadingAgent(
  state: OptimisticChatViewState,
  agent: AgentUuid | null,
): OptimisticChatViewState {
  if (state.readingAgent === agent) return state;
  return { ...state, readingAgent: agent };
}

// The override holding the given fields, or nothing when none is left.
function settledOverride(fields: SettledChatViewOverride): SettledChatViewOverride | undefined {
  const kept = Object.entries(fields).filter(([, field]) => field !== undefined);
  return kept.length === 0 ? undefined : Object.fromEntries(kept);
}

function mergeSettledChange(
  prev: SettledChatViewOverride | undefined,
  entry: PendingChatViewMutation,
  confirmed: LiveChatViewState | null,
  settledAtSeq: number,
): SettledChatViewOverride | undefined {
  let hidden = prev?.hidden;
  let seenSeqAtLeast = prev?.seenSeqAtLeast;
  let clearedManualRevision = prev?.clearedManualRevision;
  let markedUnread = prev?.markedUnread;
  let answeredQuestions = prev?.answeredQuestions;

  if (entry.change.action === "answer_questions") {
    answeredQuestions = { value: true, mutationId: entry.id, settledAtSeq };
  } else if (confirmed === null) {
    throw new Error("A view write settles with the confirmed view.");
  } else switch (entry.change.action) {
    case "set_chat_visibility":
      if (!hidden || entry.id >= hidden.mutationId) {
        hidden = { value: confirmed.hidden, mutationId: entry.id, settledAtSeq };
      }
      break;
    case "advance_chat_seen": {
      const target = seenSeqAtLeast
        ? maxSeq(seenSeqAtLeast.value, confirmed.seen_seq)
        : confirmed.seen_seq;
      if (!seenSeqAtLeast || BigInt(target) > BigInt(seenSeqAtLeast.value)) {
        seenSeqAtLeast = { value: target, mutationId: entry.id, settledAtSeq };
      }
      break;
    }
    case "clear_chat_unread": {
      const observed = entry.change.observed_revision;
      const confirmedRev = confirmed.manual_unread_revision;
      if (confirmedRev === null) {
        if (!clearedManualRevision || BigInt(observed) >= BigInt(clearedManualRevision.value)) {
          clearedManualRevision = {
            value: observed,
            mutationId: entry.id,
            settledAtSeq,
            confirmedUnread: confirmed.unread,
          };
        }
        if (markedUnread && BigInt(markedUnread.value) <= BigInt(observed)) {
          markedUnread = undefined;
        }
      } else if (BigInt(confirmedRev) > BigInt(observed)) {
        if (markedUnread && BigInt(markedUnread.value) <= BigInt(observed)) {
          markedUnread = undefined;
        }
      }
      break;
    }
    case "mark_chat_unread": {
      const confirmedRev = confirmed.manual_unread_revision;
      if (confirmedRev !== null) {
        if (!markedUnread || entry.id >= markedUnread.mutationId) {
          markedUnread = { value: confirmedRev, mutationId: entry.id, settledAtSeq };
        }
        if (clearedManualRevision && BigInt(clearedManualRevision.value) < BigInt(confirmedRev)) {
          clearedManualRevision = undefined;
        }
      }
      break;
    }
  }

  return settledOverride({ hidden, seenSeqAtLeast, clearedManualRevision, markedUnread, answeredQuestions });
}

export function settlePendingChatView(
  state: OptimisticChatViewState,
  id: number,
  confirmed: LiveChatViewState | null,
  settledAtSeq: number,
): OptimisticChatViewState {
  const entry = state.pending.find((candidate) => candidate.id === id);
  if (!entry) return state;
  const pending = state.pending.filter((candidate) => candidate.id !== id);
  const nextOverride = mergeSettledChange(state.settled.get(entry.agent), entry, confirmed, settledAtSeq);
  const settled = new Map(state.settled);
  if (nextOverride) settled.set(entry.agent, nextOverride);
  else settled.delete(entry.agent);
  return { ...state, pending, settled };
}

// meiva:note
// Each settled field converges independently instead of dropping the whole override when an
// unrelated field updates first. Monotonic fields (seen_seq, cleared manual revision) never
// drop early; toggle/mark fields (hidden, markedUnread) converge either on matching value or
// once a roster fetch started strictly after settlement completes.
function pruneSettledForView(
  override: SettledChatViewOverride,
  serverView: LiveChatViewState,
  pollStartedAtSeq?: number,
): SettledChatViewOverride | undefined {
  let changed = false;
  let hidden = override.hidden;
  let seenSeqAtLeast = override.seenSeqAtLeast;
  let clearedManualRevision = override.clearedManualRevision;
  let markedUnread = override.markedUnread;
  let answeredQuestions = override.answeredQuestions;

  // Only a read started after the answer was accepted can tell of a question asked since.
  if (answeredQuestions && pollStartedAtSeq !== undefined && pollStartedAtSeq >= answeredQuestions.settledAtSeq) {
    answeredQuestions = undefined;
    changed = true;
  }

  if (hidden && (
    serverView.hidden === hidden.value ||
    (pollStartedAtSeq !== undefined && pollStartedAtSeq >= hidden.settledAtSeq)
  )) {
    hidden = undefined;
    changed = true;
  }

  if (seenSeqAtLeast && BigInt(serverView.seen_seq) >= BigInt(seenSeqAtLeast.value)) {
    seenSeqAtLeast = undefined;
    changed = true;
  }

  if (clearedManualRevision && (
    serverView.manual_unread_revision === null ||
    BigInt(serverView.manual_unread_revision) > BigInt(clearedManualRevision.value)
  )) {
    clearedManualRevision = undefined;
    changed = true;
  }

  if (markedUnread && (
    (serverView.manual_unread_revision !== null &&
      BigInt(serverView.manual_unread_revision) >= BigInt(markedUnread.value)) ||
    (pollStartedAtSeq !== undefined && pollStartedAtSeq >= markedUnread.settledAtSeq)
  )) {
    markedUnread = undefined;
    changed = true;
  }

  if (!changed) return override;
  return settledOverride({ hidden, seenSeqAtLeast, clearedManualRevision, markedUnread, answeredQuestions });
}

export function pruneSettledRoster(
  state: OptimisticChatViewState,
  agents: readonly { readonly agent: AgentUuid; readonly chat_view?: LiveChatViewState | null }[],
  pollStartedAtSeq?: number,
): OptimisticChatViewState {
  if (state.settled.size === 0) return state;
  let nextSettled: Map<AgentUuid, SettledChatViewOverride> | null = null;
  for (const row of agents) {
    const override = state.settled.get(row.agent);
    if (!override || !row.chat_view) continue;
    const pruned = pruneSettledForView(override, row.chat_view, pollStartedAtSeq);
    if (pruned === override) continue;
    nextSettled ??= new Map(state.settled);
    if (pruned) nextSettled.set(row.agent, pruned);
    else nextSettled.delete(row.agent);
  }
  return nextSettled ? { ...state, settled: nextSettled } : state;
}

function applySettledOverride(
  serverView: LiveChatViewState,
  settled: SettledChatViewOverride,
): LiveChatViewState {
  let view = serverView;
  if (settled.answeredQuestions && view.has_open_question) {
    view = { ...view, has_open_question: false };
  }
  if (settled.hidden && view.hidden !== settled.hidden.value) {
    view = { ...view, hidden: settled.hidden.value };
  }
  if (
    settled.clearedManualRevision &&
    view.manual_unread_revision !== null &&
    BigInt(view.manual_unread_revision) <= BigInt(settled.clearedManualRevision.value)
  ) {
    view = {
      ...view,
      manual_unread_revision: null,
      unread: settled.clearedManualRevision.confirmedUnread,
    };
  }
  if (
    settled.markedUnread &&
    (view.manual_unread_revision === null ||
      BigInt(view.manual_unread_revision) < BigInt(settled.markedUnread.value))
  ) {
    view = {
      ...view,
      manual_unread_revision: settled.markedUnread.value,
      unread: true,
    };
  }
  if (
    settled.seenSeqAtLeast &&
    BigInt(settled.seenSeqAtLeast.value) > BigInt(view.seen_seq)
  ) {
    view = {
      ...view,
      seen_seq: settled.seenSeqAtLeast.value,
      ...(view.manual_unread_revision === null ? { unread: false } : {}),
    };
  }
  return view;
}

function applyPendingChange(
  view: LiveChatViewState,
  change: OptimisticChatViewChange,
): LiveChatViewState {
  switch (change.action) {
    case "answer_questions":
      return view.has_open_question ? { ...view, has_open_question: false } : view;
    case "set_chat_visibility":
      return view.hidden === change.hidden ? view : { ...view, hidden: change.hidden };
    case "advance_chat_seen": {
      if (BigInt(change.up_to_seq) <= BigInt(view.seen_seq)) return view;
      return {
        ...view,
        seen_seq: change.up_to_seq,
        ...(view.manual_unread_revision === null ? { unread: false } : {}),
      };
    }
    case "clear_chat_unread": {
      if (
        view.manual_unread_revision !== null &&
        BigInt(view.manual_unread_revision) <= BigInt(change.observed_revision)
      ) {
        return { ...view, manual_unread_revision: null, unread: false };
      }
      return view;
    }
    case "mark_chat_unread":
      return view.unread ? view : { ...view, unread: true };
  }
}

function projectChatView(
  agent: AgentUuid,
  serverView: LiveChatViewState,
  state: OptimisticChatViewState,
  activeReadingAgent: AgentUuid | null = state.readingAgent,
  pollStartedAtSeq?: number,
): LiveChatViewState {
  let view = serverView;
  const rawSettled = state.settled.get(agent);
  const settled = rawSettled ? pruneSettledForView(rawSettled, serverView, pollStartedAtSeq) : undefined;
  if (settled) {
    view = applySettledOverride(view, settled);
  }
  const pendingForAgent = state.pending.filter((entry) => entry.agent === agent);
  const hasPendingMark = pendingForAgent.some((entry) => entry.change.action === "mark_chat_unread");
  if (
    activeReadingAgent === agent &&
    view.unread &&
    view.manual_unread_revision === null &&
    !hasPendingMark
  ) {
    view = { ...view, unread: false };
  }
  for (const entry of pendingForAgent) {
    view = applyPendingChange(view, entry.change);
  }
  return view;
}

export function projectRosterAgents<T extends { readonly agent: AgentUuid; readonly chat_view?: LiveChatViewState | null }>(
  agents: readonly T[],
  state: OptimisticChatViewState,
  activeReadingAgent: AgentUuid | null,
  pollStartedAtSeq?: number,
): readonly T[] {
  if (state.pending.length === 0 && state.settled.size === 0 && activeReadingAgent === null) {
    return agents;
  }
  let projected: T[] | null = null;
  for (let i = 0; i < agents.length; i += 1) {
    const row = agents[i];
    if (!row.chat_view) {
      if (projected) projected.push(row);
      continue;
    }
    const nextView = projectChatView(row.agent, row.chat_view, state, activeReadingAgent, pollStartedAtSeq);
    if (nextView === row.chat_view) {
      if (projected) projected.push(row);
      continue;
    }
    projected ??= agents.slice(0, i);
    projected.push({ ...row, chat_view: nextView });
  }
  return projected ?? agents;
}
