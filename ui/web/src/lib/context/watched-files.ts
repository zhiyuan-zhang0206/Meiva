// meiva:note
// The files on show: each view that renders one names it here, and the conversation's stream asks
// the Agent's Host to report its changes. A report names one of them, and its query is read again.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
"use client";

import type { QueryKey } from "@tanstack/react-query";
import { useEffect, useMemo } from "react";
import { create } from "zustand";

import type { WatchTarget } from "../contracts/types";

export interface WatchedFile {
  /** `<agent>:<node>`, as the file panel scopes its queries. */
  readonly scope: string;
  readonly target: WatchTarget;
  readonly queryKey: QueryKey;
}

// The Host refuses more: the file on show and the workspace document.
const MAX_WATCHED = 2;

const useShownFiles = create<{ readonly files: readonly WatchedFile[] }>(() => ({ files: [] }));

/** Names `target` as on show while mounted; undefined names nothing. */
export function useWatchFile(scope: string, target: WatchTarget | undefined, queryKey: QueryKey): void {
  const named = target === undefined ? undefined : JSON.stringify({ scope, target, queryKey });
  useEffect(() => {
    if (named === undefined) return;
    const file = JSON.parse(named) as WatchedFile;
    useShownFiles.setState(({ files }) => ({ files: [...files, file] }));
    return () => useShownFiles.setState(({ files }) => ({ files: files.filter((other) => other !== file) }));
  }, [named]);
}

export function useWatchedFiles(scope: string | undefined): readonly WatchedFile[] {
  const files = useShownFiles((state) => state.files);
  return useMemo(() => files.filter((file) => file.scope === scope).slice(0, MAX_WATCHED), [files, scope]);
}
