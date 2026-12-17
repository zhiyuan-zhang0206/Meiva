"use client";

import { hashKey, useQueryClient } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";

import type { TokenUsageResponse } from "../contracts/types";

export interface TokenUsageState {
  contextTokens: number;
  maxContextTokens: number;
  /** Per-agent wind-down-reminder threshold (a fraction of the model window). */
  softCompactTokens: number;
  /** Per-agent force-compact ceiling (a fraction of the model window). */
  hardCompactTokens: number;
  /** True while the active agent's first token snapshot is still in flight
   *  (cold key, no cached value): the composer shows its loading ghost in the
   *  readout slot instead of collapsing it to a blank spacer. */
  contextPending: boolean;
}

export function useTokenUsageSnapshot(agentId: number): TokenUsageState {
  const queryClient = useQueryClient();
  const subscribe = useCallback(
    (listener: () => void) => queryClient.getQueryCache().subscribe(({ query }) => {
      if (query.queryHash === hashKey(["token-usage", agentId])) listener();
    }),
    [agentId, queryClient],
  );
  const snapshot = useCallback(
    () => queryClient.getQueryData<TokenUsageResponse>(["token-usage", agentId]),
    [agentId, queryClient],
  );
  const data = useSyncExternalStore(subscribe, snapshot, snapshot);
  return tokenUsageState(data, false);
}

function tokenUsageState(data: TokenUsageResponse | undefined, contextPending: boolean): TokenUsageState {
  return {
    contextTokens: data?.input_tokens ?? 0,
    maxContextTokens: data?.max_input_tokens ?? 0,
    softCompactTokens: data?.soft_compact_tokens ?? 0,
    hardCompactTokens: data?.hard_compact_tokens ?? 0,
    contextPending,
  };
}
