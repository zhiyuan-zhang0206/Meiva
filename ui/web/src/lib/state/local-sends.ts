"use client";

import { create } from "zustand";

import type { AgentUuid, ChatQuote, DrawnFile, HostQuote } from "../contracts/types";
import { useStagedUploads, type StagedEntry } from "./staged-uploads";

// meiva:note
// A message this page sent, from the click until its own timeline row arrives. It is the first
// stage of that row, not a second list: `placeMessages` draws it where the row will stand.
// It is kept in memory only. A failed send goes back to the composer and is never resent.
// meiva:link ui/web/src/docs/frontend-data-flow/optimistic-send.md
export interface LocalSend {
  /** The row's `browser_send_id`, which names the same message before and after the host has it. */
  readonly id: string;
  readonly content: string;
  readonly quote: HostQuote | null;
  readonly files: readonly DrawnFile[];
  /** When it was sent, on the host's clock. */
  readonly sentAt: number;
  /** When it left this page, which first waits for uploads and earlier messages. */
  readonly postedAt?: number;
  /** Set once the host has answered that it holds the message. */
  readonly accepted: boolean;
}

/** A failed send, on its way back into the composer. */
export interface ReturnedSend {
  /** The client message ID it was sent under. */
  readonly id: string;
  readonly content: string;
  readonly quote: ChatQuote | null;
  readonly attachments: readonly StagedEntry[];
}

/** One failed send as it now stands in a composer's draft. */
export interface RestoredSend {
  readonly id: string;
  readonly text: string;
  /** Why it failed, in a few words for the user. */
  readonly reason: string | null;
  /** Whether the draft, quote and files are still the ones that were sent. */
  readonly asSent: boolean;
  /** Whether its quote became the composer's quote. */
  readonly setQuote: boolean;
  readonly attachmentKeys: readonly string[];
}

/** What returning failed sends left in a composer, to tell whether it has been edited since. */
export interface Restored {
  readonly entries: readonly RestoredSend[];
  /** The draft's text after the returned ones. */
  readonly rest: string;
  readonly draft: string;
  readonly quoteText: string | null;
  readonly attachmentKeys: readonly string[];
}

export interface LocalSends {
  readonly byAgent: Readonly<Record<string, readonly LocalSend[] | undefined>>;
  /** Messages the composer has yet to hand to `onSend` and hear back from, by Agent. */
  readonly inFlight: Readonly<Record<string, number | undefined>>;
  readonly returned: Readonly<Record<string, readonly ReturnedSend[] | undefined>>;
  readonly restored: Readonly<Record<string, Restored | undefined>>;
  /** Why each failed send failed, by client message ID. */
  readonly reasons: Readonly<Record<string, string | undefined>>;
  explain: (id: string, reason: string) => void;
  /** Failed sends the host may hold after all: a lost or late answer says nothing. */
  readonly doubtful: Readonly<Record<string, readonly string[] | undefined>>;
  /** Failed sends whose row has appeared, for the composer to take back out. */
  readonly arrivals: Readonly<Record<string, readonly string[] | undefined>>;
  doubt: (agent: AgentUuid, id: string) => void;
  arrived: (agent: AgentUuid, ids: ReadonlySet<string>) => void;
  takeArrivals: (agent: AgentUuid) => readonly string[];
  keepRestored: (agent: string, restored: Restored | undefined) => void;
  add: (agent: AgentUuid, send: LocalSend) => void;
  holds: (agent: AgentUuid, id: string) => boolean;
  accept: (agent: AgentUuid, id: string) => void;
  /** Records that the message leaves the page now, with its files as the host names them. */
  posting: (agent: AgentUuid, id: string, at: number, files: readonly DrawnFile[]) => void;
  remove: (agent: AgentUuid, ids: ReadonlySet<string>) => void;
  /** Runs `post` after the Agent's earlier ones, so the host takes messages in the order sent. */
  inOrder: <Result>(agent: AgentUuid, post: () => Promise<Result>) => Promise<Result>;
  begin: (agent: AgentUuid) => () => void;
  giveBack: (agent: AgentUuid, returned: ReturnedSend) => void;
  takeReturned: (agent: AgentUuid) => readonly ReturnedSend[];
  release: (agent: AgentUuid) => void;
  clear: () => void;
}

/** Whether leaving the page now would lose a message the host has not taken. */
export const hasUnsettledSends = (state: LocalSends): boolean =>
  Object.values(state.inFlight).some((count) => count !== undefined && count > 0) ||
  Object.values(state.returned).some((entries) => entries !== undefined && entries.length > 0);

export const useLocalSends = create<LocalSends>()((set, get) => {
  const tails = new Map<AgentUuid, Promise<unknown>>();
  const sendsOf = (agent: AgentUuid) => get().byAgent[agent] ?? [];
  const write = (agent: AgentUuid, sends: readonly LocalSend[]) =>
    set((s) => ({ byAgent: { ...s.byAgent, [agent]: sends } }));
  const count = (agent: AgentUuid, by: number) =>
    set((s) => ({ inFlight: { ...s.inFlight, [agent]: Math.max(0, (s.inFlight[agent] ?? 0) + by) } }));
  const discard = (agent: AgentUuid, returned: readonly ReturnedSend[] | undefined) => {
    const keys = (returned ?? []).flatMap((entry) => entry.attachments.map((attachment) => attachment.key));
    if (keys.length > 0) useStagedUploads.getState().drop(agent, keys);
  };

  return {
    byAgent: {},
    inFlight: {},
    returned: {},
    restored: {},
    reasons: {},
    explain: (id, reason) => set((s) => ({ reasons: { ...s.reasons, [id]: reason } })),
    doubtful: {},
    arrivals: {},
    doubt: (agent, id) => set((s) => ({ doubtful: { ...s.doubtful, [agent]: [...(s.doubtful[agent] ?? []), id] } })),
    arrived: (agent, ids) => {
      const queued = get().returned[agent] ?? [];
      // One still on its way to a composer simply never gets there.
      discard(agent, queued.filter((entry) => ids.has(entry.id)));
      set((s) => ({
        returned: { ...s.returned, [agent]: queued.filter((entry) => !ids.has(entry.id)) },
        doubtful: { ...s.doubtful, [agent]: (s.doubtful[agent] ?? []).filter((id) => !ids.has(id)) },
        arrivals: { ...s.arrivals, [agent]: [...(s.arrivals[agent] ?? []), ...ids] },
      }));
    },
    takeArrivals: (agent) => {
      const taken = get().arrivals[agent] ?? [];
      if (taken.length > 0) set((s) => ({ arrivals: { ...s.arrivals, [agent]: undefined } }));
      return taken;
    },
    keepRestored: (agent, restored) => set((s) => ({ restored: { ...s.restored, [agent]: restored } })),
    add: (agent, send) => write(agent, [...sendsOf(agent), send]),
    holds: (agent, id) => sendsOf(agent).some((send) => send.id === id),
    accept: (agent, id) => {
      if (!sendsOf(agent).some((send) => send.id === id)) return;
      write(agent, sendsOf(agent).map((send) => send.id === id
        ? { ...send, accepted: true, files: send.files.map((file) => ({ ...file, sending: false })) }
        : send));
    },
    posting: (agent, id, at, files) => {
      if (!sendsOf(agent).some((send) => send.id === id)) return;
      write(agent, sendsOf(agent).map((send) => send.id === id ? { ...send, postedAt: at, files } : send));
    },
    remove: (agent, ids) => {
      if (!sendsOf(agent).some((send) => ids.has(send.id))) return;
      write(agent, sendsOf(agent).filter((send) => !ids.has(send.id)));
    },
    inOrder: (agent, post) => {
      const earlier = tails.get(agent);
      const result = earlier === undefined ? post() : earlier.then(post, post);
      tails.set(agent, result);
      const forget = () => { if (tails.get(agent) === result) tails.delete(agent); };
      void result.then(forget, forget);
      return result;
    },
    begin: (agent) => {
      count(agent, 1);
      return () => count(agent, -1);
    },
    giveBack: (agent, returned) =>
      set((s) => ({ returned: { ...s.returned, [agent]: [...(s.returned[agent] ?? []), returned] } })),
    takeReturned: (agent) => {
      const taken = get().returned[agent] ?? [];
      if (taken.length > 0) set((s) => ({ returned: { ...s.returned, [agent]: undefined } }));
      return taken;
    },
    release: (agent) => {
      discard(agent, get().returned[agent]);
      set((s) => ({
        byAgent: { ...s.byAgent, [agent]: undefined },
        returned: { ...s.returned, [agent]: undefined },
        restored: { ...s.restored, [agent]: undefined },
        doubtful: { ...s.doubtful, [agent]: undefined },
        arrivals: { ...s.arrivals, [agent]: undefined },
      }));
    },
    clear: () => {
      // The session is over, and `useStagedUploads.clear` drops the uploads with it.
      for (const entry of Object.values(get().returned).flatMap((entries) => entries ?? [])) {
        for (const attachment of entry.attachments) attachment.revokePreview();
      }
      tails.clear();
      set({ byAgent: {}, inFlight: {}, returned: {}, restored: {}, reasons: {}, doubtful: {}, arrivals: {} });
    },
  };
});
