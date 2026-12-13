"use client";

import { useEffect, useEffectEvent, useRef } from "react";

import { useBrowser } from "@/lib/browser/browser-provider";
import { readConversationAddress } from "@/lib/browser/navigation/navigation";
import { useStore } from "@/lib/state/store";

import { PUSHED_ENTRY, readView, withView } from "./reference-url";
import { useWorkspaceFileStore } from "./workspace-file-store";

function asRecord(state: unknown): object {
  return typeof state === "object" && state !== null ? state : {};
}

// meiva:note
// Binds the workspace file store to the page's history: the file in the address opens on load (a
// shared or reloaded link shows the same file), opening one pushes an entry, Back and Forward
// re-read it, and choosing another agent closes it (the agent switch strips it from the address).
// Mounted once, by the home view.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
export function useWorkspaceFileHistory(activeId: number | null, onOpenFile?: (agentId: number) => void): void {
  const navigation = useBrowser().navigation;
  const fileOpened = useEffectEvent((agentId: number) => onOpenFile?.(agentId));
  useEffect(() => {
    const restoreAddress = () => {
      const where = navigation.location();
      const target = where === null ? null : readView(new URL(where.href));
      useWorkspaceFileStore.getState().restore(target);
      if (target !== null) fileOpened(target.agentId);
    };
    restoreAddress();
    useWorkspaceFileStore.setState({
      navigator: {
        show(target, mode) {
          if (target !== null) fileOpened(target.agentId);
          const where = navigation.location();
          if (where === null) return;
          const url = withView(where.href, target);
          const switchesConversation = target !== null && readConversationAddress(new URL(where.href).search) !== target.agentId;
          if (mode === "push" || switchesConversation) navigation.push(url, { ...asRecord(navigation.state()), [PUSHED_ENTRY]: true });
          else navigation.replace(url, navigation.state());
          if (target !== null) useStore.getState().setActiveId(target.agentId);
        },
        back() {
          if (Reflect.get(asRecord(navigation.state()), PUSHED_ENTRY) !== true) return false;
          navigation.back();
          return true;
        },
      },
    });
    const stop = navigation.onTraverse(restoreAddress);
    return () => {
      stop();
      useWorkspaceFileStore.setState({ navigator: null });
    };
  }, [navigation]);

  // meiva:note
  // Only a switch between two agents closes the file: the first selection on load (null to the
  // address's agent) keeps the file a shared link opened. The last agent seen is remembered across a
  // passing null, so a switch through "no agent" still closes it. A traversal can restore the
  // incoming agent's file before its conversation is presented.
  const previous = useRef(activeId);
  useEffect(() => {
    if (activeId === null) return;
    const before = previous.current;
    previous.current = activeId;
    if (before === null || before === activeId) return;
    if (useWorkspaceFileStore.getState().activeFile?.agentId !== activeId) {
      useWorkspaceFileStore.getState().restore(null);
    }
  }, [activeId]);
}
