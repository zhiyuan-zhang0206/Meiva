import type { ConversationAddress } from "@/lib/contracts/types";

import { ApiError } from "../api-error";
import { readWithIdleTimeout } from "./live-stream";
import { readListEvent, type AgentList, type ListEvent } from "./live-wire";

// The Host pings every 10 seconds, so this long without a byte is a dead connection.
export const LIST_IDLE_MS = 25_000;
const RETRY_MS = [1_000, 2_000, 4_000, 8_000, 15_000, 30_000];

export type ListChange = Extract<ListEvent, { type: "changed" }>["kind"];

export interface ListState {
  readonly list: AgentList | null;
  /** The hidden Agent the stream that gave `list` was asked to include. */
  readonly focus: ConversationAddress | null;
  /** Why the last attempt failed; undefined once a stream answers again. */
  readonly failure: unknown;
  readonly retrying: boolean;
  /** Counts whole lists received: what a Host said before the last one no longer holds. */
  readonly epoch: number;
}

export interface ListSubscriber {
  readonly state?: (state: ListState) => void;
  readonly changed?: (kind: ListChange) => void;
}

export interface ListSubscription {
  /** The stream is held while any subscriber wants it `open`. */
  update(next: { readonly open: boolean; readonly focus?: ConversationAddress | null }): void;
  close(): void;
}

export async function readListStream(
  response: Response,
  emit: (event: ListEvent) => void,
  idleTimeoutMs = LIST_IDLE_MS,
): Promise<void> {
  if (!response.ok) throw new ApiError(response.status, "The Agent list is unavailable.");
  if (response.headers.get("content-type")?.split(";")[0] !== "text/event-stream" || !response.body) {
    throw new ApiError(503, "The Agent list is unavailable.");
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let tail = "";
  try {
    for (;;) {
      const next = await readWithIdleTimeout(reader, idleTimeoutMs);
      if (next.done) return;
      tail += decoder.decode(next.value, { stream: true });
      const events = tail.split("\n\n");
      tail = events.pop() ?? "";
      for (const event of events) {
        if (!event.startsWith("data: ")) throw new Error("Invalid Agent list frame.");
        emit(readListEvent(JSON.parse(event.slice(6))));
      }
    }
  } finally {
    void reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

/** The signed-in session's side of the list: what it holds, and how to ask the Host. */
export interface ListSource {
  /** The rows the session holds; null before the first list and after a sign-out. */
  current(): AgentList | null;
  /** Reads one stream to its end, keeping the session's rows as the frames say. */
  read(focus: ConversationAddress | null, signal: AbortSignal, emit: (event: ListEvent) => void): Promise<void>;
}

/** One stream for all of the page's readers of the list, reopened for as long as one wants it. */
export function createListFollower(source: ListSource) {
  const subscribers = new Map<ListSubscriber, { open: boolean; focus: ConversationAddress | null }>();
  let running: { readonly stop: AbortController; readonly focus: ConversationAddress | null; wake(): void } | null = null;
  let state: ListState = { list: null, focus: null, failure: undefined, retrying: false, epoch: 0 };

  function publish(next: Partial<ListState>): void {
    state = { ...state, ...next };
    for (const subscriber of subscribers.keys()) subscriber.state?.(state);
  }

  async function follow(focus: ConversationAddress | null, stop: AbortSignal, waitFor: (ms: number) => Promise<void>) {
    let attempt = 0;
    // Asked again after each wait: it can turn true during one.
    const stopped = () => stop.aborted;
    while (!stopped()) {
      publish({ list: source.current(), retrying: true });
      try {
        await source.read(focus, stop, (event) => {
          if (stop.aborted) return;
          attempt = 0;
          if (event.type === "roster") {
            publish({
              list: source.current(), focus, failure: undefined, retrying: false,
              epoch: state.epoch + (event.reset ? 1 : 0),
            });
          } else if (event.type === "changed") {
            for (const subscriber of subscribers.keys()) subscriber.changed?.(event.kind);
          }
        });
      } catch (error: unknown) {
        if (stopped()) return;
        console.warn("[agent-list] stream failed", error);
        publish({ list: source.current(), failure: error, retrying: false });
      }
      if (stopped()) return;
      await waitFor(RETRY_MS[Math.min(attempt, RETRY_MS.length - 1)]);
      attempt += 1;
    }
  }

  function start(focus: ConversationAddress | null): void {
    const stop = new AbortController();
    let wake: () => void = () => undefined;
    const waitFor = (ms: number) => new Promise<void>((resolve) => {
      const timer = setTimeout(resolve, ms);
      wake = () => {
        clearTimeout(timer);
        resolve();
      };
      stop.signal.addEventListener("abort", () => wake(), { once: true });
    });
    running = { stop, focus, wake: () => wake() };
    void follow(focus, stop.signal, waitFor);
  }

  function reconcile(): void {
    const wanting = [...subscribers.values()].filter(({ open }) => open);
    const focus = wanting.find((wanted) => wanted.focus !== null)?.focus ?? null;
    if (running !== null && wanting.length > 0 && running.focus === focus) return;
    running?.stop.abort();
    running = null;
    if (wanting.length > 0) start(focus);
  }

  return {
    follow(subscriber: ListSubscriber): ListSubscription {
      subscribers.set(subscriber, { open: false, focus: null });
      subscriber.state?.({ ...state, list: source.current() });
      return {
        update({ open, focus = null }) {
          if (!subscribers.has(subscriber)) return;
          subscribers.set(subscriber, { open, focus });
          reconcile();
        },
        close() {
          subscribers.delete(subscriber);
          reconcile();
        },
      };
    },
    retry(): void {
      running?.wake();
    },
  };
}
