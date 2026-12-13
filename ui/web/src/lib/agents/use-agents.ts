"use client";

// Visible cards come from one roster. Hidden cards are read by ID.
import { queryOptions, skipToken, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef } from "react";

import type { BrowserStorage } from "../browser/browser";
import { useBrowser } from "../browser/browser-provider";
import { readConversationAlias } from "../browser/navigation/navigation";
import { FILE_PARAM, LEGACY_PARAM, VIEW_PARAMS } from "../context/reference-url";
import { errMsg } from "../contracts/errors";
import type { AgentRoster, AgentRow } from "../contracts/types";
import { AGENT_DETAIL_QUERY_KEY, AGENTS_QUERY_KEY } from "../fold/agents";
import { useStore } from "../state/store";
import { useApi, useFrozenChat } from "../transport/transport-context";
import { useAgentActions } from "./use-agent-actions";

export { AGENTS_QUERY_KEY, isAgentRunning } from "../fold/agents";
export type { PendingAction } from "./use-agent-actions";

const EMPTY_ROSTER: AgentRoster = { agents: [], ancestors: [] };
const ACTIVE_ID_KEY = "meiva.active.agent_id";

// meiva:note
// The remembered selection is the page's local storage, read and written through the browser
// port. `absent` (never set here) and `unavailable` (a private window, disabled site data) both
// leave the selection working for the session; it just stops being remembered.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
function rememberedAgent(storage: BrowserStorage): string | null {
  const stored = storage.read(ACTIVE_ID_KEY);
  return stored.state === "found" ? stored.value : null;
}

function rememberAgent(storage: BrowserStorage, id: number | null): void {
  if (id === null) storage.remove(ACTIVE_ID_KEY);
  else storage.write(ACTIVE_ID_KEY, String(id));
}

export function useAgentRoster() {
  const client = useApi();
  return useQuery({
    queryKey: AGENTS_QUERY_KEY,
    queryFn: ({ signal }) => client.getAgentRoster(signal),
    staleTime: Infinity,
  });
}

function agentDetailOptions(
  client: ReturnType<typeof useApi>,
  roster: ReturnType<typeof useAgentRoster>,
  id: number | null,
) {
  const visible = roster.data?.agents.find((agent) => agent.agent_id === id);
  return {
    visible,
    query: queryOptions({
      queryKey: [...AGENT_DETAIL_QUERY_KEY, id],
      queryFn: id === null ? skipToken : ({ signal }: { signal: AbortSignal }) => client.getAgent(id, signal),
      enabled: !roster.isPending && visible === undefined && id !== null,
      staleTime: Infinity,
      gcTime: 0,
      retry: false,
    }),
  };
}

export function useAgent(id: number | null) {
  const client = useApi();
  const roster = useAgentRoster();
  const { visible, query } = agentDetailOptions(client, roster, id);
  const detail = useQuery(query);
  return { data: visible ?? detail.data, error: visible ? null : detail.error };
}

export function useAgentCards(ids: readonly number[]): (AgentRow | undefined)[] {
  const client = useApi();
  const roster = useAgentRoster();
  const reads = ids.map((id) => agentDetailOptions(client, roster, id));
  const details = useQueries({ queries: reads.map(({ query }) => query) });
  return reads.map(({ visible }, index) => visible ?? details[index]?.data);
}

export function useAgents(showError: (msg: string) => void) {
  const queryClient = useQueryClient();
  const frozenChat = useFrozenChat();
  // meiva:note
  // The page's address and its local storage enter through the browser port: the hook steers
  // history, deep links and the remembered selection by the values the port returns, and a test
  // hands in `fakeBrowser()` instead of arranging a global.
  // meiva:link ui/web/src/docs/frontend-state/navigation-history.md
  const browser = useBrowser();
  const navigation = browser.navigation;
  const selectionStorage = browser.local;
  const roster = useAgentRoster();
  const { agents, ancestors, nodes } = roster.data ?? EMPTY_ROSTER;
  const activeId = useStore((state) => state.activeId);
  const setActiveId = useStore((state) => state.setActiveId);
  const hydrated = useRef(false);
  const previousId = useRef<number | null>(null);
  const traversal = useRef(false);
  const invalidAlias = useRef(false);
  const selected = useAgent(activeId);
  const activeAgent = selected.data;
  const actionAgents = activeAgent && !agents.some((agent) => agent.agent_id === activeId) ? [...agents, activeAgent] : agents;
  const actions = useAgentActions(showError, actionAgents);

  useEffect(() => {
    if (roster.error) showError(`Agent roster: ${errMsg(roster.error)}`);
    if (selected.error) showError(`Selected agent: ${errMsg(selected.error)}`);
  }, [roster.error, selected.error, showError]);

  useEffect(() => {
    const location = navigation.location();
    const search = location?.search ?? "";
    const parameters = new URLSearchParams(search);
    const raw = frozenChat ? readConversationAlias(search) : parameters.get("agent_id");
    invalidAlias.current = frozenChat && parameters.has("agent_id") && raw === null;
    const remembered = invalidAlias.current ? null : rememberedAgent(selectionStorage);
    const candidate = [raw, remembered].map(Number).find((id) => Number.isSafeInteger(id) && id > 0);
    if (candidate != null) setActiveId(candidate);
    else if (invalidAlias.current) setActiveId(null);
    hydrated.current = true;
  }, [frozenChat, navigation, selectionStorage, setActiveId]);

  // meiva:note
  // Switching agents is a history entry: Back opens the agent that was selected
  // before, Forward the one selected after. The entry the app loads on is
  // rewritten in place, so arriving never leaves a duplicate behind, and a
  // traversal never pushes the entry it is restoring - the popstate handler
  // marks it so this effect rewrites that entry instead of adding a second one.
  // Each entry keeps its own copy of the router's state object rather than
  // sharing one (user report 2026-10-20).
  // meiva:link ui/web/src/docs/frontend-state/navigation-history.md
  useEffect(() => {
    if (!hydrated.current) return;
    const id = useStore.getState().activeId;
    if (id === null && invalidAlias.current) return;
    invalidAlias.current = false;
    const previous = previousId.current;
    previousId.current = id;
    rememberAgent(selectionStorage, id);
    const location = navigation.location();
    if (location === null) return;
    const url = new URL(location.href);
    const selected = id == null ? null : String(id);
    if (url.searchParams.get("agent_id") !== selected) {
      if (selected == null) url.searchParams.delete("agent_id");
      else url.searchParams.set("agent_id", selected);
      url.searchParams.delete(FILE_PARAM);
      url.searchParams.delete(LEGACY_PARAM);
      for (const param of VIEW_PARAMS) url.searchParams.delete(param);
    }
    const push = !traversal.current && previous != null && id != null && previous !== id;
    traversal.current = false;
    if (url.href === location.href) return;
    const rawState: unknown = navigation.state();
    const state: Record<string, unknown> =
      typeof rawState === "object" && rawState !== null && !Array.isArray(rawState)
        ? { ...rawState }
        : {};
    if (push) navigation.push(url.href, state);
    else navigation.replace(url.href, state);
  }, [activeId, navigation, selectionStorage]);

  useEffect(() => {
    const restore = () => {
      const location = navigation.location();
      const search = location?.search ?? "";
      const parameters = new URLSearchParams(search);
      const raw = frozenChat ? readConversationAlias(search) : parameters.get("agent_id");
      invalidAlias.current = frozenChat && parameters.has("agent_id") && raw === null;
      const next = raw == null ? null : Number(raw);
      if (next !== null && !(Number.isSafeInteger(next) && next > 0)) return;
      if (next === useStore.getState().activeId) return;
      traversal.current = true;
      setActiveId(next);
    };
    return navigation.onTraverse(restore);
  }, [frozenChat, navigation, setActiveId]);

  useEffect(() => {
    if (!roster.isSuccess || invalidAlias.current || useStore.getState().activeId != null) return;
    const first = agents.find((agent) => agent.display_to_user !== false);
    if (first) setActiveId(first.agent_id);
  }, [agents, roster.isSuccess, setActiveId]);

  const refresh = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: AGENTS_QUERY_KEY });
  }, [queryClient]);
  return { agents, ancestors, nodes, activeAgent, activeId, setActiveId, isLoading: roster.isLoading, refresh, ...actions };
}
