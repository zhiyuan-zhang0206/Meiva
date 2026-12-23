import { useEffect, useRef } from "react";

import type { LiveChatClient, LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { usePageVisible } from "@/lib/transport/page-visible";
import type { PageHandle } from "@/lib/transport/transport";

const BACKOFF_MS = [1000, 2000, 4000, 8000, 15_000, 30_000];

export function reconnectDelay(attempt: number): number {
  return BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)];
}

export function useLiveStream(
  row: LiveChatAgent | undefined,
  client: LiveChatClient,
  page: PageHandle,
  afterRev: string | undefined,
  onFrame: (frame: LiveChatFrame) => void,
  onResync: () => void,
) {
  const callbacks = useRef({ onFrame, onResync });
  useEffect(() => {
    callbacks.current = { onFrame, onResync };
  }, [onFrame, onResync]);

  const scope = row ? `${row.node}:${row.agent}:${row.harness}:${row.alias ?? ""}` : undefined;
  const lastRevRef = useRef<string | undefined>(afterRev);
  // Over HTTP/1.1 a browser opens six connections per site, for all its tabs together. A stream
  // holds one, so a tab nobody sees gives its own back and catches up when it is shown again.
  const visible = usePageVisible(page);

  useEffect(() => {
    lastRevRef.current = afterRev;
  }, [scope, afterRev]);

  useEffect(() => {
    if (!row || !scope || afterRev === undefined || !visible) return;
    let active = true;
    let attempt = 0;
    let abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;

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
        row,
        abort.signal,
        (frame) => {
          if (!active) return;
          if (frame.type === "resync") {
            callbacks.current.onResync();
            abort.abort();
            return;
          }
          if (frame.type === "item_upsert") {
            const current = lastRevRef.current;
            if (current === undefined || BigInt(frame.item.rev) > BigInt(current)) {
              lastRevRef.current = frame.item.rev;
            }
          }
          callbacks.current.onFrame(frame);
        },
        () => {
          attempt = 0;
        },
        lastRevRef.current ?? afterRev,
      ).then(reconnect, reconnect);
    };

    connect();
    return () => {
      active = false;
      if (timer !== undefined) clearTimeout(timer);
      abort.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, scope, afterRev, visible]);
}
