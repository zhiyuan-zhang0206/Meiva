// meiva:link ui/web/src/docs/frontend-components/fleet-view.md

"use client";

import { useQuery, type QueryClient } from "@tanstack/react-query";

import { useApi } from "../transport/transport-context";
import type { QuestionItem } from "../contracts/types";

// meiva:note
// The unresolved-questions queries (GET /api/questions/open?agent_id=<id>), one per agent.
export const QUESTIONS_QUERY_KEY = ["questions"] as const;

// meiva:note
// Cached shape of one agent's open questions under [...QUESTIONS_QUERY_KEY, agentId].
export interface QuestionsFeedWire {
  awaiting: QuestionItem[];
}

export interface QuestionsFeed {
  // meiva:link meiva_builtins/plugins/meiva_fleet/docs/ask.md
  // meiva:note
  // Unresolved questions across the fleet, oldest first.
  awaiting: QuestionItem[];
  // meiva:note
  // The fetch failed. Stale-while-error: `awaiting` keeps its last data; the
  //  view flags the failure so "no questions" is never indistinguishable from
  //  "couldn't load".
  error: boolean;
  // meiva:note
  // First load in flight with nothing loaded yet.
  isLoading: boolean;
}

// meiva:note
// One agent's open questions, whole. The key sits under QUESTIONS_QUERY_KEY, so SSE question
// events and post-submit invalidation refetch authoritative server truth.
export function useQuestions(agentId: number | null): QuestionsFeed {
  const api = useApi();
  const feedQuery = useQuery({
    queryKey: [...QUESTIONS_QUERY_KEY, agentId],
    enabled: agentId !== null,
    queryFn: () => api.getAgentQuestions(agentId ?? 0),
  });

  return {
    awaiting: feedQuery.data?.awaiting ?? [],
    error: feedQuery.isError,
    isLoading: feedQuery.isLoading,
  };
}

// meiva:note
// Refetch open questions from the server after an authoritative submit completes.
export function invalidateOpenQuestions(queryClient: QueryClient): Promise<void> {
  return queryClient.invalidateQueries({ queryKey: QUESTIONS_QUERY_KEY });
}

// meiva:note
// Take the server's latest open set of one agent after a submission found the set changed:
// replaces that agent's cached set and lets the next refetch reconcile it.
export function replaceAgentQuestions(queryClient: QueryClient, agentId: number, open: QuestionItem[]): void {
  queryClient.setQueryData<QuestionsFeedWire>([...QUESTIONS_QUERY_KEY, agentId], (old) => {
    if (!old) return old;
    return { ...old, awaiting: open };
  });
  void queryClient.invalidateQueries({ queryKey: QUESTIONS_QUERY_KEY });
}
