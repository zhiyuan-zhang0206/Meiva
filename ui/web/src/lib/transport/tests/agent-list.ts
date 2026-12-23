// meiva:note
// A Host's side of the held Agent list, for tests: each stream opens with the whole list and then
// gets what differs, as the Host sends it. Streams end when the page closes them.
import type { ConversationAddress } from "@/lib/contracts/types";

import type { ListState, LiveChatClient } from "../host/live";
import type { AgentList, LiveChatAgent } from "../host/live-wire";

export interface ListSnapshot {
  readonly agents: readonly LiveChatAgent[];
  readonly unavailable_hosts?: readonly string[];
  readonly pending_hosts?: readonly string[];
  /** How far every answering Host has written. */
  readonly seq?: number;
  readonly releases?: Readonly<Record<string, string>>;
}

interface Held {
  sent: Map<string, string>;
  started: boolean;
  readonly send: (text: string) => void;
}

function rosterFrame(held: Held, snapshot: ListSnapshot): string {
  const rows = new Map(snapshot.agents.map((row) => [row.agent as string, JSON.stringify(row)]));
  const changed = snapshot.agents.filter((row) => held.sent.get(row.agent) !== rows.get(row.agent));
  const removed = [...held.sent.keys()].filter((agent) => !rows.has(agent));
  const reset = !held.started;
  held.sent = rows;
  held.started = true;
  const nodes = new Set([...snapshot.agents.map(({ node }) => node), ...Object.keys(snapshot.releases ?? {})]);
  for (const node of [...(snapshot.unavailable_hosts ?? []), ...(snapshot.pending_hosts ?? [])]) nodes.delete(node);
  return JSON.stringify({
    type: "roster", reset, agents: changed, removed,
    unavailable_hosts: snapshot.unavailable_hosts ?? [], pending_hosts: snapshot.pending_hosts ?? [],
    hosts: Object.fromEntries([...nodes].map((node) => [
      node, { seq: snapshot.seq ?? 1, release: snapshot.releases?.[node] ?? null },
    ])),
  });
}

export function fakeAgentList(answer: (focus: string | null) => ListSnapshot) {
  const paths: string[] = [];
  const open = new Set<Held & { readonly focus: string | null; readonly end: () => void }>();
  return {
    /** The path of every stream opened, closed or not. */
    paths,
    get held() { return open.size; },
    open: (path: string, signal?: AbortSignal | null): Promise<Response> => {
      paths.push(path);
      let cancelled: () => void = () => undefined;
      const focus = new URL(path, "http://fake.local").searchParams.get("focus");
      const encoder = new TextEncoder();
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          const stream = {
            focus, sent: new Map<string, string>(), started: false,
            send: (text: string) => controller.enqueue(encoder.encode(`data: ${text}\n\n`)),
            end: () => { if (open.delete(stream)) controller.close(); },
          };
          open.add(stream);
          cancelled = () => { open.delete(stream); };
          signal?.addEventListener("abort", stream.end, { once: true });
          stream.send(rosterFrame(stream, answer(focus)));
        },
        cancel() { cancelled(); },
      });
      return Promise.resolve(new Response(body, { headers: { "content-type": "text/event-stream" } }));
    },
    /** Send every open stream what `answer` says now. */
    push(): void {
      for (const stream of open) stream.send(rosterFrame(stream, answer(stream.focus)));
    },
    changed(kind: "notifications" | "schedules"): void {
      for (const stream of open) stream.send(JSON.stringify({ type: "changed", kind }));
    },
    /** The connections drop. */
    drop(): void {
      for (const stream of [...open]) stream.end();
    },
  };
}

export const noAgentList = (): Promise<Response> => Promise.reject(new Error("unexpected Agent list stream"));

/** The next whole read of the list: what a new stream says first, or why it failed. */
export function readAgentList(client: LiveChatClient, focus: ConversationAddress | null = null): Promise<AgentList> {
  return new Promise((resolve, reject) => {
    const before: { state?: ListState } = {};
    const held = client.followList({
      state(state) {
        const start = before.state;
        if (start === undefined) return;
        if (state.epoch > start.epoch && state.list !== null) resolve(state.list);
        else if (state.failure !== undefined && state.failure !== start.failure) {
          reject(state.failure instanceof Error ? state.failure : new Error("The Agent list failed."));
        } else return;
        held.close();
      },
    });
    client.followList({ state: (state) => { before.state = state; } }).close();
    held.update({ open: true, focus });
  });
}

/** A stream that says what the `ListSnapshot` body says, once, and stays open; a failed answer
 *  stays as it is. */
export async function asListStream(response: Response, path: string, signal?: AbortSignal | null): Promise<Response> {
  if (!response.ok) return response;
  const snapshot = await response.json() as ListSnapshot;
  return fakeAgentList(() => snapshot).open(path, signal);
}

export const isListPath = (path: string): boolean => path.split("?")[0] === "/api/chat/live/agents/stream";
