"use client";

// Visible cards come from one roster. Hidden cards are read by ID.
import { queryOptions, skipToken, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef } from "react";

import type { BrowserStorage } from "../browser/browser";
import { useBrowser } from "../browser/browser-provider";
import { parseConversationAddress, readConversationAddress } from "../browser/navigation/navigation";
import { legacyConversationId, liveConversationAddress, type ConversationAddress, type LiveConversationLink } from "../contracts/types";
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

function rememberAgent(storage: BrowserStorage, id: ConversationAddress | null): void {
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

export function useArchivedConversationId(address: ConversationAddress | null): number | null {
  const id = legacyConversationId(address);
  const roster = useAgentRoster();
  const nodeChat = useFrozenChat();
  if (!nodeChat || id === null) return id;
  return roster.data?.agents.some((agent) => agent.agent_id === id) ? id : null;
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

export function useAgents(showError: (msg: string) => void, liveAgents?: readonly LiveConversationLink[]) {
  const queryClient = useQueryClient();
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
  const previousId = useRef<ConversationAddress | null>(null);
  const traversal = useRef(false);
  const invalidAddress = useRef(false);
  const selected = useAgent(useArchivedConversationId(activeId));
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
    const address = readConversationAddress(search);
    invalidAddress.current = new URLSearchParams(search).has("agent_id") && address === null;
    const remembered = invalidAddress.current ? null : parseConversationAddress(rememberedAgent(selectionStorage));
    const candidate = address ?? remembered;
    if (candidate !== null || invalidAddress.current) setActiveId(candidate);
    hydrated.current = true;
  }, [navigation, selectionStorage, setActiveId]);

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
    if (id === null && invalidAddress.current) {
      previousId.current = null;
      traversal.current = false;
      return;
    }
    invalidAddress.current = false;
    const previous = previousId.current;
    previousId.current = id;
    rememberAgent(selectionStorage, id);
    const location = navigation.location();
    if (location === null) return;
    const url = new URL(location.href);
    const selected = id == null ? null : String(id);
    const values = url.searchParams.getAll("agent_id");
    const sameAddress = selected === null ? values.length === 0 : values.length === 1 && values[0] === selected;
    if (!sameAddress) {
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
      const next = readConversationAddress(search);
      invalidAddress.current = new URLSearchParams(search).has("agent_id") && next === null;
      if (next === useStore.getState().activeId) return;
      traversal.current = true;
      setActiveId(next);
    };
    return navigation.onTraverse(restore);
  }, [navigation, setActiveId]);

  useEffect(() => {
    if (roster.isPending || invalidAddress.current || useStore.getState().activeId != null) return;
    const first = agents.find((agent) => agent.display_to_user !== false);
    const firstLive = liveAgents?.find((agent) => !agent.chat_view?.hidden);
    const candidate = first?.agent_id ?? (firstLive ? liveConversationAddress(firstLive) : undefined);
    if (candidate !== undefined) setActiveId(candidate);
  }, [agents, roster.isPending, liveAgents, setActiveId]);

  const refresh = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: AGENTS_QUERY_KEY });
  }, [queryClient]);
  return { agents, ancestors, nodes, activeAgent, activeId, setActiveId, isLoading: roster.isLoading, refresh, ...actions };
}
