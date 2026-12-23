// meiva:note
// The files on show: each view that renders one names it here, and the conversation's stream asks
// the Agent's Host to report its changes. A report names one of them, and its query is read again.
// meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
"use client";

import type { QueryKey } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { create } from "zustand";

import { ApiError } from "../transport/api";
import { MAX_WATCHED_FILE_CHARS, MAX_WATCHED_FILES } from "../contracts/constants-generated";
import type { WatchTarget } from "../contracts/types";

export interface WatchedFile {
  /** `<agent>:<node>`, as the file panel scopes its queries. */
  readonly scope: string;
  readonly target: WatchTarget;
  readonly queryKey: QueryKey;
}

// Reads of one changing file are at least this far apart.
const READ_GAP_MS = 1_000;

const useShownFiles = create<{ readonly files: readonly WatchedFile[] }>(() => ({ files: [] }));

/** What a view's read of the file says so far. */
export interface FileRead {
  readonly data: unknown;
  readonly error: unknown;
  readonly isFetching: boolean;
}

// The Host refuses the whole stream over a target it cannot parse, so only one it has read, or
// has said is not there, is named. Undefined while neither is known.
function accepted({ data, error, isFetching }: FileRead): boolean | undefined {
  if (data !== undefined || (error instanceof ApiError && error.code === "file_not_found")) return true;
  // A missing file's error is cleared while it is read again.
  return isFetching ? undefined : false;
}

/** Names `target` as on show while mounted; undefined names nothing. */
export function useWatchFile(scope: string, target: WatchTarget | undefined, queryKey: QueryKey, read: FileRead): void {
  const file = target === undefined ? undefined : { scope, target, queryKey };
  const named = JSON.stringify(file);
  const known = accepted(read);
  // Callers build a new target and key on each render: hold the first until what they name changes.
  const [held, setHeld] = useState({ named, file, watched: known === true });
  const watched = known ?? (held.named === named && held.watched);
  if (held.named !== named || held.watched !== watched) setHeld({ named, file, watched });
  useEffect(() => {
    const shown = held.watched ? held.file : undefined;
    if (shown === undefined) return;
    useShownFiles.setState(({ files }) => ({ files: [...files, shown] }));
    return () => useShownFiles.setState(({ files }) => ({ files: files.filter((other) => other !== shown) }));
  }, [held]);
}

// The files of `scope` the Host accepts together.
function withinLimits(files: readonly WatchedFile[], scope: string | undefined): readonly WatchedFile[] {
  const taken: WatchedFile[] = [];
  let chars = 0;
  for (const file of files) {
    if (file.scope !== scope || taken.length === MAX_WATCHED_FILES) continue;
    const length = JSON.stringify(file.target).length;
    if (chars + length > MAX_WATCHED_FILE_CHARS) continue;
    chars += length;
    taken.push(file);
  }
  return taken;
}

export function useWatchedFiles(scope: string | undefined): readonly WatchedFile[] {
  const files = useShownFiles((state) => state.files);
  return useMemo(() => withinLimits(files, scope), [files, scope]);
}

/**
 * Reads files reported as changed. One file is never read twice at once, which would cancel a
 * slow read for as long as the file keeps changing: changes during a read, or in the pause after
 * it, are one more read.
 */
export function spacedReads(read: (queryKey: QueryKey) => Promise<void>): (file: WatchedFile) => void {
  const changed = new Set<string>();
  const reading = new Set<string>();
  async function follow(name: string, queryKey: QueryKey): Promise<void> {
    reading.add(name);
    while (changed.delete(name)) {
      await read(queryKey);
      await new Promise((resolve) => setTimeout(resolve, READ_GAP_MS));
    }
    reading.delete(name);
  }
  return ({ queryKey }) => {
    const name = JSON.stringify(queryKey);
    changed.add(name);
    if (!reading.has(name)) void follow(name, queryKey);
  };
}
