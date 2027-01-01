import { useEffect, useRef } from "react";

import type { LiveChatClient, LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import type { WatchedFile } from "@/lib/context/watched-files";
import { isTimelinePreview } from "./timeline/timeline-view-model";
import { usePageVisible } from "@/lib/transport/page-visible";
import type { PageHandle } from "@/lib/transport/transport";

const BACKOFF_MS = [1000, 2000, 4000, 8000, 15_000, 30_000];

export function reconnectDelay(attempt: number): number {
  return BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)];
}

const NO_FILES: readonly WatchedFile[] = [];

export type ConversationFrame = Exclude<LiveChatFrame, { type: "file_changed" }>;

export function useLiveStream(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  page: PageHandle,
  afterRev: string | undefined,
  onFrame: (frame: ConversationFrame) => void,
  onResync: () => void,
  files: readonly WatchedFile[] = NO_FILES,
  onFileChanged: (file: WatchedFile) => void = () => undefined,
) {
  const callbacks = useRef({ onFrame, onResync, onFileChanged });
  const rowRef = useRef(row);
  const filesRef = useRef(files);
  useEffect(() => {
    callbacks.current = { onFrame, onResync, onFileChanged };
  }, [onFrame, onResync, onFileChanged]);
  useEffect(() => {
    rowRef.current = row;
    filesRef.current = files;
  }, [row, files]);
  // Other files on show reopen the stream, which continues from the last revision seen.
  const watching = JSON.stringify(files);

  const scope = row ? `${row.node}:${row.agent}:${row.harness}:${row.alias ?? ""}` : undefined;
  const lastRevRef = useRef<string | undefined>(afterRev);
  // Over HTTP/1.1 a browser opens six connections per site, for all its tabs together. A stream
  // holds one, so a tab nobody sees gives its own back and catches up when it is shown again.
  const visible = usePageVisible(page);

  useEffect(() => {
    lastRevRef.current = afterRev;
  }, [scope, afterRev]);

  useEffect(() => {
    if (!scope || afterRev === undefined || !visible) return;
    let active = true;
    let attempt = 0;
    let abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const target = rowRef.current;
    const watched = filesRef.current;
    if (!target) return;

    // A stream that ends without an error ends here too: a Host that stops closes it normally.
    const reconnect = () => {
      if (!active) return;
      const delay = reconnectDelay(attempt);
      attempt += 1;
      timer = setTimeout(connect, delay);
    };

    const connect = () => {
      if (!active) return;
      abort = new AbortController();
      void client.watch(
        target,
        abort.signal,
        (frame) => {
          if (!active) return;
          if (frame.type === "resync") {
            callbacks.current.onResync();
            abort.abort();
            return;
          }
          if (frame.type === "file_changed") {
            const file = watched.at(frame.watch);
            if (file) callbacks.current.onFileChanged(file);
            return;
          }
          const rev = frame.type === "run_state" ? frame.replay_head_rev :
            frame.type === "item_upsert" && !frame.replay && !isTimelinePreview(frame.item) ? frame.rev : undefined;
          callbacks.current.onFrame(frame);
          if (rev != null && (lastRevRef.current === undefined || BigInt(rev) > BigInt(lastRevRef.current))) {
            lastRevRef.current = rev;
          }
        },
        () => {
          attempt = 0;
        },
        lastRevRef.current ?? afterRev,
        watched.map((file) => file.target),
      ).then(reconnect, reconnect);
    };

    connect();
    return () => {
      active = false;
      if (timer !== undefined) clearTimeout(timer);
      abort.abort();
    };
  }, [client, scope, afterRev, visible, watching]);
}
