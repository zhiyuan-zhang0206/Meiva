"use client";

import { useEffect, useState } from "react";

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { ApiError } from "@/lib/transport/api";
import type { LiveChatClient, LiveChatFrame } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";
import { reconnectDelay } from "@/lib/transport/stream/sse-plan";

interface Draft {
  readonly key: string;
  readonly inbox: string;
  readonly index: number;
  readonly text: string;
}

type Drafts = ReadonlyMap<string, Draft>;
const EMPTY: Drafts = new Map();
const MAX_BLOCK_CHARS = 64_000;

export function foldLiveDraft(drafts: Drafts, frame: LiveChatFrame): Drafts {
  if (frame.kind !== "runtime_draft") return EMPTY;
  const key = `${frame.inbox_id}:${frame.block}`;
  const before = drafts.get(key);
  if (frame.index === 0 && !before && drafts.size < 64) {
    return new Map(drafts).set(key, { key, inbox: frame.inbox_id, index: 0, text: frame.text });
  }
  if (!before) return drafts;
  const next = new Map(drafts);
  if (frame.index !== before.index + 1 || before.text.length + frame.text.length > MAX_BLOCK_CHARS) {
    next.delete(key);
  } else {
    next.set(key, { ...before, index: frame.index, text: before.text + frame.text });
  }
  return next;
}

export function useLiveStream(row: LiveChatAgent | undefined, client: LiveChatClient, refresh: () => Promise<void>) {
  const [sample, setSample] = useState<{ row: LiveChatAgent; drafts: Drafts }>();
  useEffect(() => {
    if (!row) return;
    const abort = new AbortController();
    let failures = 0;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let drafts = EMPTY;

    function discard() {
      drafts = EMPTY;
      setSample(undefined);
    }

    async function connect(grant: LiveChatAgent) {
      let reconnect = true;
      const connection = { opened: false };
      try {
        await client.watch(grant, abort.signal, (frame) => {
          connection.opened = true;
          failures = 0;
          if (frame.kind !== "runtime_draft") void refresh();
          drafts = foldLiveDraft(drafts, frame);
          setSample({ row: grant, drafts });
        });
      } catch (error: unknown) {
        reconnect = !(error instanceof ApiError && [401, 403, 404, 405, 409].includes(error.status));
      }
      if (abort.signal.aborted) return;
      discard();
      if (connection.opened) void refresh();
      if (reconnect) {
        retry = setTimeout(() => void connect(grant), reconnectDelay(failures++, 1_000, 20_000));
      }
    }

    void connect(row);
    return () => {
      abort.abort();
      clearTimeout(retry);
    };
  }, [row, client, refresh]);

  return sample?.row === row ? sample?.drafts ?? EMPTY : EMPTY;
}

export function draftTimelineItems(drafts: Drafts, activeInbox: string | undefined): BackendTimelineItem[] {
  return Array.from(drafts.values(), ({ key, inbox, text }): BackendTimelineItem | null =>
    inbox === activeInbox ? {
      item_id: `owner-live-draft:${key}`,
      kind: "agent_chat",
      payload: text,
      source: null,
      inbound_id: null,
      created_at: null,
      show_timestamp: false,
      partial: true,
      user_facing: true,
      runtimeQuoteEligible: false,
    } : null,
  ).filter((item) => item !== null);
}
