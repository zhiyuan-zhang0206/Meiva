"use client";

import { useEffect, useRef } from "react";

import type { BrowserStorage } from "../browser/browser";
import { useBrowser } from "../browser/browser-provider";
import { parseConversationAddress, readConversationAddress } from "../browser/navigation/navigation";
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
// The selected conversation is the store's `activeId`, kept in step with the page address, the
// session history and the remembered selection. The page's address and its local storage enter
// through the browser port, so a test hands in `fakeBrowser()` instead of arranging a global.
// With nothing selected, the first visible live conversation is opened.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
export function useConversationSelection(liveAgents: readonly LiveConversationLink[] | undefined): void {
  const browser = useBrowser();
  const navigation = browser.navigation;
  const selectionStorage = browser.local;
  const activeId = useStore((state) => state.activeId);
  const setActiveId = useStore((state) => state.setActiveId);
  const hydrated = useRef(false);
  const previousId = useRef<ConversationAddress | null>(null);
  const traversal = useRef(false);
  const invalidAddress = useRef(false);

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
  // sharing one.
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
      url.searchParams.delete(VIEW_PARAM);
      url.searchParams.delete(VIEW_LINES_PARAM);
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
    if (invalidAddress.current || useStore.getState().activeId != null || useStore.getState().creatingAgent) return;
    const firstLive = liveAgents?.find((agent) => !agent.chat_view?.hidden);
    if (firstLive !== undefined) setActiveId(liveConversationAddress(firstLive));
  }, [liveAgents, setActiveId]);
}
