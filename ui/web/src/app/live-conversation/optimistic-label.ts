import type { AgentUuid } from "@/lib/contracts/types";
import type { AppliedAt } from "@/lib/transport/host/live-wire";

export interface PendingLabelMutation {
  readonly id: number;
  readonly agent: AgentUuid;
  readonly label: string | null;
}

export interface SettledLabelOverride {
  readonly value: string | null;
  readonly mutationId: number;
  readonly at: AppliedAt;
}

export interface OptimisticLabelState {
  readonly pending: readonly PendingLabelMutation[];
  readonly settled: ReadonlyMap<AgentUuid, SettledLabelOverride>;
}

export const EMPTY_OPTIMISTIC_LABELS: OptimisticLabelState = {
  pending: [],
  settled: new Map(),
};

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
  at: AppliedAt,
): OptimisticLabelState {
  const entry = state.pending.find((candidate) => candidate.id === id);
  if (!entry) return state;
  const pending = state.pending.filter((candidate) => candidate.id !== id);
  const prev = state.settled.get(entry.agent);
  if (prev && id < prev.mutationId) {
    return { ...state, pending };
  }
  const settled = new Map(state.settled);
  settled.set(entry.agent, { value: confirmed, mutationId: id, at });
  return { pending, settled };
}

export function pruneSettledLabels(
  state: OptimisticLabelState,
  covered: (at: AppliedAt) => boolean,
): OptimisticLabelState {
  const kept = [...state.settled].filter(([, override]) => !covered(override.at));
  return kept.length === state.settled.size ? state : { ...state, settled: new Map(kept) };
}

export function projectRosterLabels<T extends { readonly agent: AgentUuid; readonly label?: string | null }>(
  agents: readonly T[],
  state: OptimisticLabelState,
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
    } else if (settled) {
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
