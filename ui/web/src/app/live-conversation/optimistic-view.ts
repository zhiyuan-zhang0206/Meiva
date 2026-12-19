import type { LiveChatViewChange, LiveChatViewState } from "@/lib/contracts/types";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";

export interface SettledChatViewOverride {
  readonly baseline: LiveChatViewState;
  readonly confirmed: LiveChatViewState;
  readonly remainingPolls: number;
}

export interface PendingChatViewOp {
  readonly id: number;
  readonly scope: string;
  readonly change: LiveChatViewChange;
}

export function chatViewScope(row: Pick<LiveChatAgent, "agent" | "node">): string {
  return `${row.agent}:${row.node}`;
}

export function chatViewsEqual(a: LiveChatViewState, b: LiveChatViewState): boolean {
  return a.hidden === b.hidden &&
    a.unread === b.unread &&
    a.seen_seq === b.seen_seq &&
    a.manual_unread_revision === b.manual_unread_revision;
}

export function applyOptimisticChatView(
  view: LiveChatViewState,
  change: LiveChatViewChange,
): LiveChatViewState {
  switch (change.action) {
    case "mark_chat_unread":
      return { ...view, unread: true };
    case "clear_chat_unread":
      return {
        ...view,
        manual_unread_revision: view.manual_unread_revision === change.observed_revision
          ? null
          : view.manual_unread_revision,
        unread: false,
      };
    case "advance_chat_seen": {
      const seen_seq = BigInt(change.up_to_seq) > BigInt(view.seen_seq) ? change.up_to_seq : view.seen_seq;
      return {
        ...view,
        seen_seq,
        unread: view.manual_unread_revision === null ? false : view.unread,
      };
    }
    case "set_chat_visibility":
      return { ...view, hidden: change.hidden };
  }
}

export function resolveOptimisticChatView(
  serverView: LiveChatViewState,
  settled: SettledChatViewOverride | undefined,
  pendingChanges: readonly LiveChatViewChange[],
): LiveChatViewState {
  const initial = settled !== undefined && chatViewsEqual(serverView, settled.baseline)
    ? settled.confirmed
    : serverView;
  return pendingChanges.reduce(applyOptimisticChatView, initial);
}

export function pruneSettledOverrides(
  overrides: ReadonlyMap<string, SettledChatViewOverride>,
  agents: readonly LiveChatAgent[],
): ReadonlyMap<string, SettledChatViewOverride> {
  if (overrides.size === 0) return overrides;
  const byScope = new Map(agents.map((row) => [chatViewScope(row), row.chat_view] as const));
  const next = new Map<string, SettledChatViewOverride>();
  for (const [scope, entry] of overrides) {
    const serverView = byScope.get(scope);
    if (!serverView || !chatViewsEqual(serverView, entry.baseline) || entry.remainingPolls <= 1) {
      continue;
    }
    next.set(scope, { ...entry, remainingPolls: entry.remainingPolls - 1 });
  }
  return next;
}
