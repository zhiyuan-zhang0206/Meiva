import type { AgentUuid } from "@/lib/contracts/types";

export interface PendingLabelMutation {
  readonly id: number;
  readonly agent: AgentUuid;
  readonly label: string | null;
}

export interface SettledLabelOverride {
  readonly value: string | null;
  readonly mutationId: number;
  readonly settledAtSeq: number;
}

export interface OptimisticLabelState {
  readonly pending: readonly PendingLabelMutation[];
  readonly settled: ReadonlyMap<AgentUuid, SettledLabelOverride>;
}

export const EMPTY_OPTIMISTIC_LABELS: OptimisticLabelState = {
  pending: [],
  settled: new Map(),
};

function normalizeLabel(label: string | null | undefined): string | null {
  return label ?? null;
}

function shouldPruneSettledLabel(
  override: SettledLabelOverride,
  serverLabel: string | null | undefined,
  pollStartedAtSeq?: number,
): boolean {
  return (
    normalizeLabel(serverLabel) === override.value ||
    (pollStartedAtSeq !== undefined && pollStartedAtSeq >= override.settledAtSeq)
  );
}

export function addPendingLabel(
  state: OptimisticLabelState,
  entry: PendingLabelMutation,
): OptimisticLabelState {
  return { ...state, pending: [...state.pending, entry] };
}

export function removePendingLabel(
  state: OptimisticLabelState,
  id: number,
): OptimisticLabelState {
  const pending = state.pending.filter((entry) => entry.id !== id);
  if (pending.length === state.pending.length) return state;
  return { ...state, pending };
}

export function settlePendingLabel(
  state: OptimisticLabelState,
  id: number,
  confirmed: string | null,
  settledAtSeq: number,
): OptimisticLabelState {
  const entry = state.pending.find((candidate) => candidate.id === id);
  if (!entry) return state;
  const pending = state.pending.filter((candidate) => candidate.id !== id);
  const prev = state.settled.get(entry.agent);
  if (prev && id < prev.mutationId) {
    return { ...state, pending };
  }
  const settled = new Map(state.settled);
  settled.set(entry.agent, { value: confirmed, mutationId: id, settledAtSeq });
  return { pending, settled };
}

export function pruneSettledLabels(
  state: OptimisticLabelState,
  agents: readonly { readonly agent: AgentUuid; readonly label?: string | null }[],
  pollStartedAtSeq?: number,
): OptimisticLabelState {
  if (state.settled.size === 0) return state;
  let nextSettled: Map<AgentUuid, SettledLabelOverride> | null = null;
  for (const row of agents) {
    const override = state.settled.get(row.agent);
    if (!override || !shouldPruneSettledLabel(override, row.label, pollStartedAtSeq)) continue;
    nextSettled ??= new Map(state.settled);
    nextSettled.delete(row.agent);
  }
  return nextSettled ? { ...state, settled: nextSettled } : state;
}

export function projectRosterLabels<T extends { readonly agent: AgentUuid; readonly label?: string | null }>(
  agents: readonly T[],
  state: OptimisticLabelState,
  pollStartedAtSeq?: number,
): readonly T[] {
  if (state.pending.length === 0 && state.settled.size === 0) return agents;
  let projected: T[] | null = null;
  for (let i = 0; i < agents.length; i += 1) {
    const row = agents[i];
    let latestPending: PendingLabelMutation | undefined;
    for (const entry of state.pending) {
      if (entry.agent === row.agent && (!latestPending || entry.id >= latestPending.id)) {
        latestPending = entry;
      }
    }
    const settled = state.settled.get(row.agent);
    let nextLabel = row.label;
    if (latestPending && (!settled || latestPending.id >= settled.mutationId)) {
      nextLabel = latestPending.label ?? undefined;
    } else if (settled && !shouldPruneSettledLabel(settled, row.label, pollStartedAtSeq)) {
      nextLabel = settled.value ?? undefined;
    }
    if (nextLabel === row.label) {
      if (projected) projected.push(row);
      continue;
    }
    projected ??= agents.slice(0, i);
    projected.push({ ...row, label: nextLabel });
  }
  return projected ?? agents;
}
