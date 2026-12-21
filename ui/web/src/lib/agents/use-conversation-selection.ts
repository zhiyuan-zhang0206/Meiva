"use client";

import { useEffect, useRef } from "react";

import type { BrowserStorage } from "../browser/browser";
import { useBrowser } from "../browser/browser-provider";
import { NEW_AGENT_PARAM, NEW_AGENT_VALUE, parseConversationAddress, readConversationAddress, readsNewAgent } from "../browser/navigation/navigation";
import { liveConversationAddress, type ConversationAddress, type LiveConversationLink } from "../contracts/types";
import { VIEW_LINES_PARAM, VIEW_PARAM } from "../context/reference-url";
import { useStore } from "../state/store";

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

// meiva:note
// What the home page shows, as one comparable value: the New Agent view or a conversation's
// address. Two entries are the same view exactly when their keys are equal.
type ViewKey = "new-agent" | `agent:${ConversationAddress}` | null;

function viewKey(creatingAgent: boolean, id: ConversationAddress | null): ViewKey {
  if (creatingAgent) return "new-agent";
  return id === null ? null : `agent:${id}`;
}

// meiva:note
// Rewrites `url` to address the view, leaving it untouched when it already does so the open file
// (`view`, `lines`) survives a re-render. A different view drops the file: it belongs to the
// conversation that was open.
function addressView(url: URL, creatingAgent: boolean, id: ConversationAddress | null): void {
  const values = url.searchParams.getAll("agent_id");
  const selected = id === null ? null : String(id);
  const same = creatingAgent
    ? readsNewAgent(url.search)
    : !url.searchParams.has(NEW_AGENT_PARAM) &&
      (selected === null ? values.length === 0 : values.length === 1 && values[0] === selected);
  if (same) return;
  url.searchParams.delete("agent_id");
  url.searchParams.delete(NEW_AGENT_PARAM);
  url.searchParams.delete(VIEW_PARAM);
  url.searchParams.delete(VIEW_LINES_PARAM);
  if (creatingAgent) url.searchParams.set(NEW_AGENT_PARAM, NEW_AGENT_VALUE);
  else if (selected !== null) url.searchParams.set("agent_id", selected);
}

// meiva:note
// The home page's view (the store's `activeId`, or `creatingAgent` for the New Agent view) is kept
// in step with the page address, the session history and the remembered selection. The page's
// address and its local storage enter through the browser port, so a test hands in `fakeBrowser()`
// instead of arranging a global. With nothing selected and New Agent closed, the first visible
// live conversation is opened.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
export function useConversationSelection(liveAgents: readonly LiveConversationLink[] | undefined): void {
  const browser = useBrowser();
  const navigation = browser.navigation;
  const selectionStorage = browser.local;
  const activeId = useStore((state) => state.activeId);
  const creatingAgent = useStore((state) => state.creatingAgent);
  const setActiveId = useStore((state) => state.setActiveId);
  const openNewAgent = useStore((state) => state.openNewAgent);
  const hydrated = useRef(false);
  const previousView = useRef<ViewKey>(null);
  const traversal = useRef(false);
  const invalidAddress = useRef(false);

  useEffect(() => {
    const location = navigation.location();
    const search = location?.search ?? "";
    hydrated.current = true;
    if (readsNewAgent(search)) {
      openNewAgent();
      return;
    }
    const address = readConversationAddress(search);
    invalidAddress.current = new URLSearchParams(search).has("agent_id") && address === null;
    const remembered = invalidAddress.current ? null : parseConversationAddress(rememberedAgent(selectionStorage));
    const candidate = address ?? remembered;
    if (candidate !== null || invalidAddress.current) setActiveId(candidate);
  }, [navigation, selectionStorage, setActiveId, openNewAgent]);

  // meiva:note
  // Changing the view is a history entry: Back opens the agent, or the New Agent view, that was
  // shown before, Forward the one shown after. The entry the app loads on is rewritten in place,
  // so arriving never leaves a duplicate behind, and a traversal never pushes the entry it is
  // restoring - the popstate handler marks it so this effect rewrites that entry instead of adding
  // a second one. Each entry keeps its own copy of the router's state object rather than sharing
  // one.
  // meiva:link ui/web/src/docs/frontend-state/navigation-history.md
  useEffect(() => {
    if (!hydrated.current) return;
    const state = useStore.getState();
    const id = state.activeId;
    const view = viewKey(state.creatingAgent, id);
    if (view === null && invalidAddress.current) {
      previousView.current = null;
      traversal.current = false;
      return;
    }
    invalidAddress.current = false;
    const previous = previousView.current;
    previousView.current = view;
    rememberAgent(selectionStorage, id);
    const location = navigation.location();
    if (location === null) return;
    const url = new URL(location.href);
    addressView(url, state.creatingAgent, id);
    const push = !traversal.current && previous !== null && view !== null && previous !== view;
    traversal.current = false;
    if (url.href === location.href) return;
    const rawState: unknown = navigation.state();
    const historyState: Record<string, unknown> =
      typeof rawState === "object" && rawState !== null && !Array.isArray(rawState)
        ? { ...rawState }
        : {};
    if (push) navigation.push(url.href, historyState);
    else navigation.replace(url.href, historyState);
  }, [activeId, creatingAgent, navigation, selectionStorage]);

  useEffect(() => {
    const restore = () => {
      const location = navigation.location();
      const search = location?.search ?? "";
      const current = useStore.getState();
      if (readsNewAgent(search)) {
        invalidAddress.current = false;
        if (current.creatingAgent) return;
        traversal.current = true;
        openNewAgent();
        return;
      }
      const next = readConversationAddress(search);
      invalidAddress.current = new URLSearchParams(search).has("agent_id") && next === null;
      if (!current.creatingAgent && next === current.activeId) return;
      traversal.current = true;
      setActiveId(next);
    };
    return navigation.onTraverse(restore);
  }, [navigation, setActiveId, openNewAgent]);

  useEffect(() => {
    if (invalidAddress.current || useStore.getState().activeId != null || useStore.getState().creatingAgent) return;
    const firstLive = liveAgents?.find((agent) => !agent.chat_view?.hidden);
    if (firstLive !== undefined) setActiveId(liveConversationAddress(firstLive));
  }, [liveAgents, setActiveId]);
}
