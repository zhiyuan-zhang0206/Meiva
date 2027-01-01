import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Composer } from "@/components/conversation/composer";
import { UnifiedComposerDock } from "@/components/conversation/dock/unified-composer-dock";
import { TimelineView } from "@/components/timeline";
import type { AgentStepsSnapshot, PendingQuestion } from "@/lib/contracts/types";
import { useWatchFile } from "@/lib/context/watched-files";
import { MAX_WATCHED_FILE_CHARS } from "@/lib/contracts/constants-generated";
import { useLocalSends } from "@/lib/state/local-sends";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import { useStore } from "@/lib/state/store";
import { noAgentList } from "@/lib/transport/host/tests/agent-list";
import { createLiveChatClient, type HostAttachmentUpload, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent, TimelineItemV4, TimelinePageV4 } from "@/lib/transport/host/live-wire";
import { FakePage } from "@/lib/transport/tests/fake-page";
import { PageProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { deferred, type Deferred } from "@/test-support/deferred";
import { fakePagePort } from "@/test-support/page";

import { ApiError } from "@/lib/transport/api";
import { sendFailureReason, useLiveConversation } from "../view";

afterEach(() => {
  useStagedUploads.getState().clear();
  useLocalSends.getState().clear();
});

const port = fakePagePort();
const AGENT = "0190a000-0000-7000-8000-00000045a121";
const row: LiveChatAgent = {
  agent: AGENT,
  node: "mini",
  harness: "claude_code",
  alias: "42",
  capabilities: { stop: true, attachments: true },
};

function v4Item(overrides: Partial<TimelineItemV4> & Pick<TimelineItemV4, "item_id" | "seq" | "rev" | "kind" | "payload">): TimelineItemV4 {
  return {
    status: "completed",
    show_timestamp: true,
    body_state: "available",
    created_at: "2026-12-21T00:00:00Z",
    meta: {},
    ...overrides,
  };
}

function v4Page(items: readonly TimelineItemV4[], overrides: Partial<TimelinePageV4> = {}): TimelinePageV4 {
  const head = items.at(-1);
  return {
    head_seq: head?.seq ?? "0",
    head_rev: head?.rev ?? "0",
    items: [...items],
    next_before_seq: null,
    next_after_seq: null,
    active_turn_id: null,
    run_status: "idle",
    server_now: "2026-12-21T00:00:05Z",
    ...overrides,
  };
}

function Harness({
  client,
  onReady,
}: {
  readonly client: ReturnType<typeof createLiveChatClient>;
  readonly onReady?: (state: ReturnType<typeof useLiveConversation>) => void;
}) {
  const conv = useLiveConversation(row, client);
  onReady?.(conv);
  return (
    <div>
      <div data-testid="run-status">{conv.attachedRunning ? "running" : "idle"}</div>
      <div data-testid="loading">{String(conv.loading)}</div>
      <div data-testid="has-more">{String(conv.hasMoreOlder)}</div>
      <button type="button" onClick={() => conv.loadOlder(true)}>Older</button>
      <button type="button" onClick={() => conv.stop()}>Stop</button>
      <button type="button" onClick={() => void conv.submit("hi", [], "msg-1")}>Send</button>
      <UnifiedComposerDock
        agentId={row.agent}
        pendingMessages={conv.pendingMessages}
        pendingReady={conv.available}
      />
      <TimelineView
        items={conv.items}
        turnActive={conv.hasActiveWork}
        activeTurnStartedAt={conv.activeTurnStartedAt}
      />
    </div>
  );
}

function renderHarness(
  client: ReturnType<typeof createLiveChatClient>,
  onReady?: (conv: ReturnType<typeof useLiveConversation>) => void,
  page = new FakePage(),
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return renderWithBrowser(
    <PageProvider page={fakePagePort(page)}>
      <WallClockProvider wallNow={() => Date.parse("2026-12-21T00:00:05Z")}>
        <QueryClientProvider client={qc}>
          <Harness client={client} onReady={onReady} />
        </QueryClientProvider>
      </WallClockProvider>
    </PageProvider>,
  );
}

describe("useLiveConversation v4 single-track flow", () => {
  it("cold-loads GET /timeline, opens SSE with after_rev=head_rev, applies item_upsert/item_delta, and reloads on resync", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const calls: string[] = [];
    let emitFrame: ((frame: LiveChatFrame) => void) | undefined;
    let loadCount = 0;

    const initialPage = v4Page([
      v4Item({ item_id: "inbox:1", seq: "1", rev: "1", kind: "user_message", source: "user", inbox_id: 1, payload: "Deploy v4" }),
      v4Item({ item_id: "r1", seq: "2", rev: "2", kind: "reasoning", payload: "Checking diff" }),
      v4Item({ item_id: "pub:1", seq: "3", rev: "3", kind: "assistant_message", payload: "Initial reply" }),
    ], { head_seq: "3", head_rev: "4", next_before_seq: "1" });

    const resyncedPage = v4Page([
      v4Item({ item_id: "inbox:1", seq: "1", rev: "1", kind: "user_message", source: "user", inbox_id: 1, payload: "Deploy v4" }),
      v4Item({ item_id: "pub:2", seq: "4", rev: "10", kind: "assistant_message", payload: "Reloaded snapshot" }),
    ], { head_seq: "4", head_rev: "10" });

    const client = createLiveChatClient(
      () => scope,
      (path) => {
        calls.push(path);
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) {
          loadCount += 1;
          return Promise.resolve(loadCount === 1 ? initialPage : resyncedPage);
        }
        return Promise.resolve({ agent: AGENT, operation_key: "node-send-v2:msg-1", inbox_id: 2, inserted: true });
      },
      (path, signal, emit) => {
        calls.push(path);
        emitFrame = emit;
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
    noAgentList,
    );

    renderHarness(client);
    await waitFor(() => expect(screen.getByText("Initial reply")).toBeTruthy());
    expect(calls.some((p) => p.includes("/timeline?") && p.includes("limit=128"))).toBe(true);
    expect(calls.some((p) => p.includes("/stream?") && p.includes("after_rev=4"))).toBe(true);

    // 3-element rule: user message + collapsed sealed Worked block + assistant message
    expect(screen.getByText("Deploy v4")).toBeTruthy();
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 1s");
    expect(screen.queryByText("Checking diff")).toBeNull();
    expect(screen.getByText("Initial reply")).toBeTruthy();

    // Stream a new assistant_message with item_upsert + item_delta + terminal overwrite
    act(() => {
      emitFrame?.({
        type: "item_upsert",
        rev: "5",
        delta_seq: 0,
        item: v4Item({ item_id: "s1", seq: "4", rev: "5", kind: "assistant_message", status: "streaming", payload: "Hello" }),
      });
    });
    act(() => emitFrame?.({ type: "run_state", active_turn_id: "turn-1", run_status: "running" }));
    await waitFor(() => expect(screen.getByTestId("run-status").textContent).toBe("running"));
    act(() => {
      emitFrame?.({ type: "item_delta", item_id: "s1", base_rev: "5", delta_seq: 1, delta: " world" });
      // Duplicate delta_seq <= 1 must be ignored
      emitFrame?.({ type: "item_delta", item_id: "s1", base_rev: "5", delta_seq: 1, delta: " BAD" });
    });
    await waitFor(() => expect(screen.getByText("Hello world")).toBeTruthy());
    expect(screen.queryByText(/BAD/)).toBeNull();

    // Resync reloads snapshot cleanly
    act(() => {
      emitFrame?.({ type: "resync", head_seq: "4", head_rev: "10", reason: "cursor_behind" });
    });
    await waitFor(() => expect(screen.getByText("Reloaded snapshot")).toBeTruthy());
  });

  it("replaces stale rows and their paging cursor when the host cannot replay a reorder", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const pending = v4Item({
      item_id: "inbox:1", seq: "328", rev: "328", kind: "user_message", status: "pending",
      source: "user", inbox_id: 1, payload: "First question",
    });
    // The provider recorded the earlier input late. Its status changed and its row moved
    // outside the tail page, while enough other rows moved to exceed the replay limit.
    const settled = { ...pending, seq: "50", rev: "600", status: "completed" } as const;
    const recorded = v4Item({
      item_id: "pub:1", seq: "51", rev: "601", kind: "assistant_message", payload: "First answer",
    });
    const later = v4Item({
      item_id: "pub:2", seq: "327", rev: "327", kind: "assistant_message", payload: "Later answer",
    });
    const initial = v4Page([later, pending], { next_before_seq: "327" });
    const resynced = v4Page([{ ...later, seq: "328", rev: "602" }], { next_before_seq: "328" });
    let emitFrame: ((frame: LiveChatFrame) => void) | undefined;
    let tail = initial;
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (new URL(path, "http://host").searchParams.get("before_seq") === "328") {
          return Promise.resolve(v4Page([settled, recorded], { head_seq: "328", head_rev: "602" }));
        }
        return Promise.resolve(tail);
      },
      (_path, signal, emit) => {
        emitFrame = emit;
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
      noAgentList,
    );

    renderHarness(client);
    await waitFor(() => expect(screen.getByText("First question")).toBeTruthy());
    await waitFor(() => expect(emitFrame).toBeDefined());
    tail = resynced;
    act(() => emitFrame?.({ type: "resync", head_seq: "328", head_rev: "602", reason: "cursor_behind" }));
    await waitFor(() => expect(screen.queryByText("First question")).toBeNull());
    expect(screen.getByText("Later answer")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Older" }));
    await waitFor(() => expect(screen.getByText("First answer")).toBeTruthy());
    const inOrder = screen.getByText("First question").compareDocumentPosition(screen.getByText("Later answer"));
    expect(inOrder & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("reads the questions and the steps again when the stream names others than it holds", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const question = (id: number): PendingQuestion => ({
      id, title: `Question ${id}`, content: null, created_at: "2026-12-21T00:00:00Z", question: { type: "text" },
    });
    let open = [question(1)];
    let steps: AgentStepsSnapshot = { goal: null, steps: [], updated_at: null, max_visible_items: 6 };
    const reads = { questions: 0, steps: 0 };
    let emitFrame: ((frame: LiveChatFrame) => void) | undefined;
    let conv: ReturnType<typeof useLiveConversation> | undefined;
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) {
          reads.questions += 1;
          return Promise.resolve({ open });
        }
        if (path.includes("/steps")) {
          reads.steps += 1;
          return Promise.resolve(steps);
        }
        return Promise.resolve(v4Page([], { head_seq: "0", head_rev: "0" }));
      },
      (_path, signal, emit) => {
        emitFrame = emit;
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
    noAgentList,
    );
    renderHarness(client, (next) => { conv = next; });
    const names = (ids: number[], at: string | null) =>
      act(() => emitFrame?.({ type: "questions_steps", open_question_ids: ids, steps_updated_at: at }));
    await waitFor(() => {
      expect(emitFrame).toBeDefined();
      expect(conv?.pendingQuestions?.map((q) => q.id)).toEqual([1]);
      expect(conv?.steps).toBeDefined();
    });

    // What the page holds already is not read again.
    names([1], null);
    expect(reads).toEqual({ questions: 1, steps: 1 });

    open = [question(1), question(2)];
    names([1, 2], null);
    await waitFor(() => expect(conv?.pendingQuestions?.map((q) => q.id)).toEqual([1, 2]));
    open = [];
    names([], null);
    await waitFor(() => expect(conv?.pendingQuestions).toEqual([]));
    expect(reads).toEqual({ questions: 3, steps: 1 });

    const at = "2026-12-21T00:00:04Z";
    steps = {
      goal: "Ship", updated_at: at, max_visible_items: 6,
      steps: [{ title: "Look", status: "in_progress", status_changed_at: at }],
    };
    names([], at);
    await waitFor(() => expect(conv?.steps?.steps.map((step) => step.title)).toEqual(["Look"]));
    expect(reads).toEqual({ questions: 3, steps: 2 });
  });

  it("asks the stream to watch the file on show and reads that one again when it changed", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const streams: { url: string; emit: (frame: LiveChatFrame) => void }[] = [];
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        return Promise.resolve(v4Page([], { head_seq: "0", head_rev: "0" }));
      },
      (url, signal, emit) => {
        streams.push({ url, emit });
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
      noAgentList,
    );
    let reads = 0;
    function ShownFile() {
      const file = useQuery({ queryKey: ["shown-file"], queryFn: () => Promise.resolve(++reads) });
      useWatchFile(`${row.agent}:${row.node}`, { path: "report.md" }, ["shown-file"], file);
      return null;
    }
    renderWithBrowser(
      <PageProvider page={fakePagePort(new FakePage())}>
        <WallClockProvider wallNow={() => 0}>
          <QueryClientProvider client={new QueryClient()}>
            <Harness client={client} />
            <ShownFile />
          </QueryClientProvider>
        </WallClockProvider>
      </PageProvider>,
    );
    const watching = () => streams.find(({ url }) => url.includes(`watch=${encodeURIComponent('{"path":"report.md"}')}`));
    await waitFor(() => expect(watching()).toBeDefined());
    expect(reads).toBe(1);

    act(() => watching()?.emit({ type: "file_changed", watch: 0 }));
    await waitFor(() => expect(reads).toBe(2));
  });

  it("opens the stream with only the files the Host accepts", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const streams: string[] = [];
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        return Promise.resolve(v4Page([], { head_seq: "0", head_rev: "0" }));
      },
      (url, signal) => {
        streams.push(url);
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
      noAgentList,
    );
    function ShownFile({ path, failure }: { path: string; failure?: ApiError }) {
      const file = useQuery({
        queryKey: [path],
        queryFn: () => failure ? Promise.reject(failure) : Promise.resolve(path),
        retry: false,
      });
      useWatchFile(`${row.agent}:${row.node}`, { path }, [path], file);
      return null;
    }
    renderWithBrowser(
      <PageProvider page={fakePagePort(new FakePage())}>
        <WallClockProvider wallNow={() => 0}>
          <QueryClientProvider client={new QueryClient()}>
            <Harness client={client} />
            <ShownFile path="refused" failure={new ApiError(400, "Invalid", { code: "file_invalid_request" })} />
            <ShownFile path={"long".repeat(MAX_WATCHED_FILE_CHARS / 4)} />
            <ShownFile path="missing.md" failure={new ApiError(404, "Not found", { code: "file_not_found" })} />
          </QueryClientProvider>
        </WallClockProvider>
      </PageProvider>,
    );
    const watched = () => new URL(streams.at(-1) ?? "", "http://host").searchParams.getAll("watch");
    await waitFor(() => expect(watched()).toEqual(['{"path":"missing.md"}']));
  });

  it("submits with hardcoded steer delivery and cancels active_turn_id", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const sentBodies: unknown[] = [];
    const client = createLiveChatClient(
      () => scope,
      (path, _signal, body) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) {
          return Promise.resolve(v4Page([], { active_turn_id: "turn-99", run_status: "running" }));
        }
        if (path.split("?")[0].endsWith("/inbox")) {
          sentBodies.push(body);
          return Promise.resolve({ agent: AGENT, operation_key: "node-send-v2:msg-1", inbox_id: 1, inserted: true });
        }
        if (path.includes("/cancel")) {
          sentBodies.push(body);
          return Promise.resolve({ agent: AGENT, turn_id: "turn-99", cancel_requested: true });
        }
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
    noAgentList,
    );

    renderHarness(client);
    await waitFor(() => expect(screen.getByTestId("run-status").textContent).toBe("running"));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sentBodies).toHaveLength(1));
    expect(sentBodies[0]).toMatchObject({ content: "hi", delivery: "steer" });

    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(sentBodies).toHaveLength(2));
    expect(sentBodies[1]).toEqual({});
  });

  it("offers Stop and shows Working from the start of a turn to its end, without reading the page again", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    let emitFrame: ((frame: LiveChatFrame) => void) | undefined;
    let pages = 0;
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) {
          pages += 1;
          return Promise.resolve(v4Page([
            v4Item({ item_id: "inbox:1", seq: "1", rev: "1", kind: "user_message", source: "user", inbox_id: 1, payload: "6*7?" }),
          ]));
        }
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal, emit) => {
        emitFrame = emit;
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
    noAgentList,
    );
    let state: ReturnType<typeof useLiveConversation> | undefined;
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithBrowser(
      <PageProvider page={port}>
        <WallClockProvider wallNow={() => Date.parse("2026-12-21T00:00:05Z")}>
          <QueryClientProvider client={qc}>
            <Harness client={client} onReady={(next) => { state = next; }} />
          </QueryClientProvider>
        </WallClockProvider>
      </PageProvider>,
    );
    await waitFor(() => expect(emitFrame).toBeDefined());
    await waitFor(() => expect([state?.hasActiveWork, state?.canStop]).toEqual([false, false]));

    act(() => emitFrame?.({ type: "run_state", active_turn_id: "turn-1", run_status: "running" }));
    await waitFor(() => expect([state?.hasActiveWork, state?.canStop]).toEqual([true, true]));
    act(() => emitFrame?.({
      type: "item_upsert", rev: "2", delta_seq: 0,
      item: v4Item({ item_id: "s1", seq: "2", rev: "2", kind: "assistant_message", status: "streaming", payload: "42" }),
    }));
    await waitFor(() => expect([state?.hasActiveWork, state?.canStop]).toEqual([true, true]));

    act(() => emitFrame?.({ type: "run_state", active_turn_id: null, run_status: "idle" }));
    await waitFor(() => expect([state?.hasActiveWork, state?.canStop, state?.attachedRunning]).toEqual([false, false, false]));
    expect(pages).toBe(1);
  });

  it("moves a picked-up message from the dock before the turn is projected", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    let emitFrame: ((frame: LiveChatFrame) => void) | undefined;
    const pendingItem = v4Item({
      item_id: "inbox:55",
      seq: "2",
      rev: "2",
      kind: "user_message",
      status: "pending",
      source: "user",
      inbox_id: 55,
      payload: "Queued while working",
    });
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) {
          return Promise.resolve(
            v4Page(
              [
                v4Item({ item_id: "inbox:1", seq: "1", rev: "1", kind: "user_message", source: "user", inbox_id: 1, payload: "First task" }),
                pendingItem,
              ],
              { head_seq: "2", head_rev: "2", run_status: "running", turn_started_at: "2026-12-20T23:59:00Z" },
            ),
          );
        }
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal, emit) => {
        emitFrame = emit;
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
    noAgentList,
    );

    const { container } = renderHarness(client);
    await waitFor(() => expect(screen.getByTestId("dock-tab-pending")).toBeTruthy());
    expect(screen.getByTestId("composer-dock").dataset.composerDock).toBe("closed");
    fireEvent.click(screen.getByTestId("dock-tab-pending"));
    expect(screen.getByTestId("dock-panel-pending").textContent).toContain("Queued while working");
    expect([...container.querySelectorAll<HTMLElement>("[data-item-id]:not([data-turn-id])")].map((el) => el.dataset.itemId)).toEqual([
      "inbox:1",
    ]);

    const pickup = {
      type: "run_state",
      run_status: "running",
      active_turn_id: "turn-1",
      turn_started_at: "2026-12-20T23:59:00Z",
      active_turn_inbox_ids: [1, 55],
    } as const satisfies LiveChatFrame;
    act(() => {
      emitFrame?.(pickup);
      emitFrame?.({
        type: "item_upsert",
        rev: "1",
        item: v4Item({
          item_id: "preview:turn-1:inbox:55",
          seq: "9223372032559808511",
          rev: "1",
          kind: "user_message",
          turn_id: "turn-1",
          inbox_id: 55,
          payload: "",
        }),
      });
    });
    await waitFor(() => expect(screen.queryByTestId("dock-tab-pending")).toBeNull());
    expect(screen.getByTestId("run-status").textContent).toBe("running");
    expect(container.querySelectorAll('[data-item-id="inbox:55"]')).toHaveLength(1);

    act(() => {
      emitFrame?.({
        type: "item_upsert",
        rev: "3",
        delta_seq: 0,
        item: { ...pendingItem, seq: "4", rev: "3", status: "completed" },
      });
    });
    await waitFor(() => expect(screen.queryByTestId("dock-tab-pending")).toBeNull());
    expect([...container.querySelectorAll<HTMLElement>("[data-item-id]:not([data-turn-id])")].map((el) => el.dataset.itemId)).toEqual([
      "inbox:1",
      "inbox:55",
    ]);
  });

  it("derives canStop from active_turn_id and shows Send vs Stop in Composer", async () => {
    const idleAgent: LiveChatAgent = { ...row, agent: "0190a000-0000-7000-8000-000000450111", alias: "111" };
    const busyAgent: LiveChatAgent = { ...row, agent: "0190a000-0000-7000-8000-000000450222", alias: "222" };
    const scope = { roster: { agents: [idleAgent, busyAgent], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const idlePageReply = deferred<TimelinePageV4>();
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes(busyAgent.agent) && path.includes("/timeline?")) {
          return Promise.resolve(v4Page([], { active_turn_id: "turn-active", run_status: "running" }));
        }
        if (path.includes(idleAgent.agent) && path.includes("/timeline?")) {
          return idlePageReply.promise;
        }
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
    noAgentList,
    );

    const diagnostics = { warn: () => undefined, error: () => undefined };
    function StopHarness({ active }: { readonly active: LiveChatAgent }) {
      const conv = useLiveConversation(active, client);
      const mode = conv.canStop ? "busy" : conv.canSend ? "idle" : "disabled";
      return (
        <>
          <div data-testid="can-stop">{String(conv.canStop)}</div>
          <Composer
            diagnostics={diagnostics}
            mode={mode}
            canSend={conv.canSend}
            onSend={conv.submit}
            onStop={conv.stop}
          />
        </>
      );
    }

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const renderView = (active: LiveChatAgent) => (
      <PageProvider page={port}>
        <WallClockProvider wallNow={() => Date.parse("2026-12-21T00:00:05Z")}>
          <QueryClientProvider client={qc}>
            <StopHarness active={active} />
          </QueryClientProvider>
        </WallClockProvider>
      </PageProvider>
    );

    const { rerender } = renderWithBrowser(renderView(busyAgent));
    await waitFor(() => expect(screen.getByTestId("can-stop").textContent).toBe("true"));
    expect(screen.getByTestId("composer-send").getAttribute("aria-label")).toBe("Stop current turn");

    // Switching to another agent whose snapshot is still loading must not expose the previous agent's active turn.
    rerender(renderView(idleAgent));
    expect(screen.getByTestId("can-stop").textContent).toBe("false");
    expect(screen.getByTestId("composer-send").getAttribute("aria-label")).toBe("Send message");

    await act(async () => {
      idlePageReply.resolve(v4Page([], { active_turn_id: null, run_status: "idle" }));
      await Promise.resolve();
    });
    expect(screen.getByTestId("can-stop").textContent).toBe("false");
    expect(screen.getByTestId("composer-send").getAttribute("aria-label")).toBe("Send message");
  });
});

// A host whose every new stream sends the rows after the cursor and then the current state.
function resumableHost() {
  const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
  const user = v4Item({ item_id: "inbox:1", seq: "1", rev: "1", kind: "user_message", source: "user", inbox_id: 1, payload: "6*7?" });
  const host = { rows: [user], turn: null as string | null, open: [] as PendingQuestion[], pages: 0 };
  let live: ((frame: LiveChatFrame) => void) | undefined;
  const sendState = () => {
    live?.({ type: "run_state", active_turn_id: host.turn, run_status: host.turn === null ? "idle" : "running" });
    live?.({ type: "questions_steps", open_question_ids: host.open.map(({ id }) => id), steps_updated_at: null });
  };
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      if (path.includes("/questions")) return Promise.resolve({ open: [...host.open] });
      if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      host.pages += 1;
      return Promise.resolve(v4Page([user]));
    },
    (path, signal, emit) => new Promise<void>((resolve) => {
      const after = BigInt(new URL(path, "http://host").searchParams.get("after_rev") ?? "0");
      live = emit;
      signal.addEventListener("abort", () => { live = undefined; resolve(); }, { once: true });
      for (const item of host.rows) if (BigInt(item.rev) > after) emit({ type: "item_upsert", rev: item.rev, item });
      sendState();
    }),
    noAgentList,
  );
  return { host, client, sendState, streaming: () => live !== undefined };
}

describe("useLiveConversation in a page that was hidden", () => {
  const question: PendingQuestion = {
    id: 7, title: "Ship it?", content: null, created_at: "2026-12-21T00:00:00Z", question: { type: "text" },
  };
  const reply = v4Item({ item_id: "a1", seq: "2", rev: "2", kind: "assistant_message", payload: "42" });

  async function mount() {
    const source = resumableHost();
    const page = new FakePage();
    let conv: ReturnType<typeof useLiveConversation> | undefined;
    renderHarness(source.client, (next) => { conv = next; }, page);
    await waitFor(() => expect(source.streaming()).toBe(true));
    return {
      ...source,
      show: (visible: boolean) => act(() => page.show(visible)),
      shown: () => ({
        rows: conv?.items.map((item) => item.payload),
        working: conv?.hasActiveWork,
        stop: conv?.canStop,
        questions: conv?.pendingQuestions?.map(({ id }) => id),
      }),
    };
  }

  it("ends Working and drops the question when both ended meanwhile", async () => {
    const view = await mount();
    view.host.turn = "turn-1";
    view.host.open = [question];
    act(view.sendState);
    await waitFor(() => expect(view.shown()).toEqual({ rows: ["6*7?"], working: true, stop: true, questions: [7] }));
    view.show(false);
    view.host.turn = null;
    view.host.open = [];
    view.host.rows.push(reply);
    view.show(true);
    await waitFor(() => expect(view.shown()).toEqual({ rows: ["6*7?", "42"], working: false, stop: false, questions: [] }));
  });

  it("shows a question asked meanwhile, and none that was also answered meanwhile", async () => {
    const view = await mount();
    view.show(false);
    view.host.turn = "turn-1";
    view.host.open = [question];
    view.show(true);
    await waitFor(() => expect(view.shown()).toEqual({ rows: ["6*7?"], working: true, stop: true, questions: [7] }));
    view.host.open = [];
    act(view.sendState);
    await waitFor(() => expect(view.shown().questions).toEqual([]));

    view.show(false);
    view.host.open = [{ ...question, id: 8 }];
    view.host.open = [];
    view.show(true);
    await waitFor(() => expect(view.streaming()).toBe(true));
    expect(view.shown()).toEqual({ rows: ["6*7?"], working: true, stop: true, questions: [] });
  });
});

describe("useLiveConversation optimistic question submission", () => {
  function q(id: number): PendingQuestion {
    return {
      id,
      title: `Question ${id}`,
      content: null,
      created_at: "2026-12-21T00:00:00Z",
      question: { type: "text" },
    };
  }

  function renderQuestionHarness(initialOpen: PendingQuestion[]) {
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const answers: { body: unknown; reply: Deferred<unknown> }[] = [];
    const client = createLiveChatClient(
      () => scope,
      (path, _signal, body) => {
        if (path.split("?")[0].endsWith("/questions")) return Promise.resolve({ open: initialOpen });
        if (path.split("?")[0].endsWith("/questions/answers")) {
          const reply = deferred<unknown>();
          answers.push({ body, reply });
          return reply.promise;
        }
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) return Promise.resolve(v4Page([]));
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
    noAgentList,
    );

    function QuestionHarness() {
      const conv = useLiveConversation(row, client);
      return (
        <UnifiedComposerDock
          agentId={row.agent}
          questions={conv.pendingQuestions}
          answerQuestions={conv.answerQuestions}
          onQuestionsSettled={conv.refreshQuestions}
          onQuestionsChanged={conv.applyQuestions}
          questionFeedback={conv.questionFeedback}
          preservedDraftIds={conv.inFlightQuestionIds}
        />
      );
    }

    useStore.setState({ questionDrafts: {} });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderWithBrowser(
      <PageProvider page={port}>
        <WallClockProvider wallNow={() => Date.parse("2026-12-21T00:00:05Z")}>
          <QueryClientProvider client={qc}>
            <QuestionHarness />
          </QueryClientProvider>
        </WallClockProvider>
      </PageProvider>,
    );
    return { answers, qc };
  }

  it("dismisses at 0ms on submit, preserves drafts until settled, and clears drafts on settled", async () => {
    const { answers } = renderQuestionHarness([q(1)]);
    const input = await screen.findByRole<HTMLTextAreaElement>("textbox");
    fireEvent.change(input, { target: { value: "Ship it" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));

    expect(screen.queryByTestId("dock-tab-questions")).toBeNull();
    expect(useStore.getState().questionDrafts[AGENT]?.[1]?.text).toBe("Ship it");
    await waitFor(() => expect(answers).toHaveLength(1));

    await act(async () => {
      const submitted = answers[0].body as { operation_key: string };
      answers[0].reply.resolve({ agent: AGENT, operation_key: submitted.operation_key, inbox_id: 1, applied: { node: "mini", seq: 2 } });
      await Promise.resolve();
    });

    await waitFor(() => expect(useStore.getState().questionDrafts[AGENT]).toBeUndefined());
  });

  it("restores latest open questions with changed notice and preserves still-open drafts on questions_changed", async () => {
    const { answers } = renderQuestionHarness([q(1), q(2)]);
    fireEvent.change(await screen.findByRole("textbox"), { target: { value: "keep me" } });
    fireEvent.click(screen.getByRole("button", { name: "Next question" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "drop me" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));

    expect(screen.queryByTestId("dock-tab-questions")).toBeNull();
    await waitFor(() => expect(answers).toHaveLength(1));

    await act(async () => {
      answers[0].reply.resolve({ code: "questions_changed", open: [q(1), q(3)] });
      await Promise.resolve();
    });

    expect((await screen.findByRole("status")).textContent).toBe(
      "The questions changed. Review them and submit again.",
    );
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("keep me");
    expect(useStore.getState().questionDrafts[AGENT]?.[2]).toBeUndefined();
  });

  it("rolls back open questions, shows error, preserves drafts, and reuses the operation key on failure", async () => {
    const { answers } = renderQuestionHarness([q(1)]);
    fireEvent.change(await screen.findByRole("textbox"), { target: { value: "retry me" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));

    expect(screen.queryByTestId("dock-tab-questions")).toBeNull();
    await waitFor(() => expect(answers).toHaveLength(1));
    const firstKey = (answers[0].body as { operation_key: string }).operation_key;

    await act(async () => {
      answers[0].reply.reject(new TypeError("network down"));
      await Promise.resolve();
    });

    expect((await screen.findByRole("alert")).textContent).toContain("Submit failed: network down");
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("retry me");

    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(answers).toHaveLength(2));
    expect((answers[1].body as { operation_key: string }).operation_key).toBe(firstKey);
  });

  // A host that holds one inbox row per message; `post` decides how each POST is answered.
  function sendingHost(run: Partial<TimelinePageV4>) {
    const posted: { content: string; body: unknown; answer: Deferred<unknown> }[] = [];
    const stream: { emit?: (frame: LiveChatFrame) => void } = {};
    const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
    const client = createLiveChatClient(
      () => scope,
      (path, _signal, body) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) return Promise.resolve(v4Page([], run));
        const answer = deferred<unknown>();
        posted.push({ content: (body as { content: string }).content, body, answer });
        return answer.promise;
      },
      (_path, signal, emit) => {
        stream.emit = emit;
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
    noAgentList,
    );
    const receipt = (id: string) => ({
      agent: AGENT, operation_key: `node-send-v2:${id}`, digest: "d", inbox_id: 7, inbox_operation_id: "o", inserted: true,
    });
    const rowFor = (id: string, content: string) => act(() => stream.emit?.({
      type: "item_upsert", rev: "1",
      item: v4Item({
        item_id: "inbox:7", seq: "1", rev: "1", kind: "user_message", status: "pending", source: "user",
        inbox_id: 7, payload: content, created_at: "2026-12-21T00:00:05Z",
        meta: { browser_send_id: `web-send:${id}` },
      }),
    }));
    return { client, posted, stream, receipt, rowFor };
  }

  const listed = (container: HTMLElement) =>
    [...container.querySelectorAll<HTMLElement>('[data-message-role="user"]')].map((el) => el.textContent);

  async function ready(run: Partial<TimelinePageV4>) {
    const host = sendingHost(run);
    let conv: ReturnType<typeof useLiveConversation> | undefined;
    const view = renderHarness(host.client, (next) => { conv = next; });
    await waitFor(() => expect(host.stream.emit).toBeDefined());
    const send = (content: string, id: string) => {
      let result: Promise<boolean> | undefined;
      act(() => { result = conv?.submit(content, [], id); });
      return result!;
    };
    return { ...host, ...view, send, conv: () => conv };
  }

  it("lists a message sent to an idle Agent at once, and its row replaces it in place", async () => {
    const { container, send, rowFor, posted, receipt, conv } = await ready({});
    const sent = send("go", "a");
    await waitFor(() => expect(listed(container)).toEqual([expect.stringContaining("go")]));
    expect(screen.queryByTestId("dock-tab-pending")).toBeNull();
    expect(conv()?.hasActiveWork).toBe(true);
    const drawn = container.querySelector('[data-message-role="user"]');

    // The row arrives before the POST is answered.
    rowFor("a", "go");
    await act(async () => { posted[0].answer.resolve(receipt("a")); await sent; });
    expect(listed(container)).toHaveLength(1);
    expect(container.querySelector('[data-message-role="user"]')).toBe(drawn);
    await waitFor(() => expect(useLocalSends.getState().byAgent[AGENT]).toEqual([]));
  });

  it("holds a message in Pending while a turn that began before it runs", async () => {
    const { container, send } = await ready({ run_status: "running", active_turn_id: "t", turn_started_at: "2026-12-21T00:00:00Z" });
    void send("later", "a");
    await waitFor(() => expect(screen.getByTestId("dock-tab-pending")).toBeTruthy());
    expect(listed(container)).toEqual([]);
  });

  it("counts a message as delivered when its row arrived although the POST failed", async () => {
    const { container, send, rowFor, posted } = await ready({});
    const sent = send("go", "a");
    await waitFor(() => expect(posted).toHaveLength(1));
    rowFor("a", "go");
    posted[0].answer.reject(new Error("connection lost"));
    await expect(sent).resolves.toBe(true);
    expect(listed(container)).toHaveLength(1);
  });

  it("posts in the order sent, and one failure leaves the next in the list", async () => {
    const { container, send, posted, receipt, rowFor } = await ready({});
    const first = send("one", "a");
    const second = send("two", "b");
    await waitFor(() => expect(listed(container)).toHaveLength(2));
    expect(posted.map((post) => post.content)).toEqual(["one"]);
    await act(async () => { posted[0].answer.reject(new Error("refused")); await first; });
    await expect(first).resolves.toBe(false);
    await waitFor(() => expect(posted.map((post) => post.content)).toEqual(["one", "two"]));
    await act(async () => { posted[1].answer.resolve(receipt("b")); await second; });
    expect(listed(container)).toEqual([expect.stringContaining("two")]);
    // The answer that failed said nothing: the row may still come, and the composer hears of it.
    rowFor("a", "one");
    await waitFor(() => expect(useLocalSends.getState().arrivals[AGENT]).toEqual(["a"]));
  });

  // The composer on a page whose uploads finish only when the test says so.
  async function uploading(sendWhileUploading = true) {
    const host = sendingHost({});
    const upload = deferred<{ file_id: string; name: string; size: number; content_type: string }>();
    const hostUploads = {
      stage: vi.fn<HostAttachmentUpload["stage"]>().mockReturnValueOnce(upload.promise)
        .mockImplementation((file, _progress, _signal, id) => id
          ? Promise.resolve({ file_id: id, name: file.name, size: file.size, content_type: file.type })
          : Promise.reject(new Error("No upload ID"))),
      discard: () => Promise.resolve(),
    };
    const diagnostics = { warn: () => undefined, error: () => undefined };
    function Page() {
      const conv = useLiveConversation(row, host.client);
      const [elsewhere, setElsewhere] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setElsewhere((now) => !now)}>Elsewhere</button>
          {!elsewhere && (
            <Composer diagnostics={diagnostics} mode="idle" canSend={conv.canSend} draftAddress={AGENT}
              hostUploads={hostUploads} onSend={conv.submit} onStop={conv.stop} />
          )}
          <TimelineView items={conv.items} turnActive={conv.hasActiveWork} />
        </>
      );
    }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = renderWithBrowser(
      <PageProvider page={port}>
        <WallClockProvider wallNow={() => Date.parse("2026-12-21T00:00:05Z")}>
          <QueryClientProvider client={qc}><Page /></QueryClientProvider>
        </WallClockProvider>
      </PageProvider>,
    );
    await waitFor(() => expect(host.stream.emit).toBeDefined());
    const input = () => screen.getByTestId<HTMLTextAreaElement>("composer-input");
    const write = (text: string) => fireEvent.change(input(), { target: { value: text } });
    const send = () => fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    write("look");
    fireEvent.drop(screen.getByTestId("composer"), {
      dataTransfer: { files: [new File(["x"], "notes.txt", { type: "text/plain" })], types: ["Files"] },
    });
    if (sendWhileUploading) send();
    const finish = () => act(async () => {
      upload.resolve({ file_id: "file-1", name: "notes.txt", size: 1, content_type: "text/plain" });
      await upload.promise;
    });
    return { ...host, ...view, hostUploads, upload, input, write, send, finish };
  }

  it("sends a message once its upload ends, ahead of one sent after it, though the reader left", async () => {
    const { container, input, write, send, finish, posted, receipt } = await uploading();
    expect(input().value).toBe("");
    write("then");
    send();
    expect(listed(container)).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Elsewhere" }));
    expect(posted).toEqual([]);
    await finish();
    await waitFor(() => expect(posted.map((post) => post.content)).toEqual(["look"]));
    expect(JSON.stringify(posted[0].body)).toContain("file-1");
    await act(async () => { posted[0].answer.resolve(receipt("a")); await posted[0].answer.promise; });
    await waitFor(() => expect(posted.map((post) => post.content)).toEqual(["look", "then"]));
  });

  it("returns the message and its file when the upload fails, keeping what was written since", async () => {
    const { container, input, write, upload, posted } = await uploading();
    write("newer");
    await act(async () => {
      upload.reject(new Error("disk full"));
      await upload.promise.catch(() => undefined);
    });
    await waitFor(() => expect(input().value).toBe("look\nnewer"));
    expect(screen.getByTestId("composer-attachments").textContent).toContain("notes.txt");
    expect(screen.getByRole("alert").textContent).toContain("notes.txt");
    expect(listed(container)).toEqual([]);
    expect(posted).toEqual([]);
  });

  it.each([
    { host: "a current", code: "attachment_unavailable", sendWhileUploading: false },
    { host: "an older", code: undefined, sendWhileUploading: true },
  ])("returns rejected attachments to the composer and resends after retry on $host host", async ({
    code, sendWhileUploading,
  }) => {
    const { container, input, send, finish, posted, hostUploads, receipt } = await uploading(sendWhileUploading);
    await finish();
    if (!sendWhileUploading) send();
    await waitFor(() => expect(posted).toHaveLength(1));
    const first = posted[0].body as { operation_key: string; attachment_ids: string[] };
    expect(first.attachment_ids).toEqual(["file-1"]);

    await act(async () => {
      posted[0].answer.reject(new ApiError(404, "refused", { code, detail: "attachment is unavailable" }));
      await posted[0].answer.promise.catch(() => undefined);
    });

    const retry = await screen.findByRole("button", { name: "Retry notes.txt" });
    const card = screen.getByTestId("composer-attachment-card");
    expect(card.getAttribute("data-status")).toBe("error");
    expect(retry.getAttribute("title")).toContain("Retry to re-upload.");
    expect(input().value).toBe("look");
    expect(screen.getByRole("alert").textContent).toContain(
      "An attachment is no longer available on the server. Retry or remove it. The message is back in the box.",
    );
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Send message" }).disabled).toBe(true);
    send();
    expect(posted).toHaveLength(1);

    fireEvent.click(retry);
    await waitFor(() => expect(card.getAttribute("data-status")).toBe("ready"));
    const retryId = hostUploads.stage.mock.lastCall?.[3];
    expect(typeof retryId).toBe("string");
    expect(retryId).not.toBe(hostUploads.stage.mock.calls[0][3]);
    send();
    await waitFor(() => expect(posted).toHaveLength(2));
    expect(posted[1].body).toMatchObject({
      operation_key: first.operation_key, attachment_ids: [retryId], content: "look",
    });
    await act(async () => {
      posted[1].answer.resolve({
        ...receipt("retry"),
        operation_key: first.operation_key,
        attachment_payload: JSON.stringify({
          attachments: [{ id: retryId, name: "notes.txt", size: 1, content_type: "text/plain" }],
        }),
      });
      await posted[1].answer.promise;
    });
    expect(input().value).toBe("");
    expect(screen.queryByTestId("composer-attachment-card")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(listed(container)).toEqual([expect.stringContaining("look")]);
  });
});

describe("sendFailureReason", () => {
  it("tells apart an unreachable host, a refusal, an unknown outcome and an expired sign-in", () => {
    const reasons = [
      new ApiError(503, "unavailable", { detail: "Unavailable hosts: one" }),
      new ApiError(409, "refused", { detail: "the server's words" }),
      new ApiError(503, "unavailable", { detail: "operation outcome may be unconfirmed" }),
      new ApiError(401, "sign in"),
    ].map(sendFailureReason);
    expect(new Set(reasons).size).toBe(4);
    expect(reasons[1]).toContain("the server's words");
  });
});

describe("first-read retry on deadline timeout", () => {
  it("retries timeline first read after TimeoutError and renders when the retry succeeds", async () => {
    vi.useFakeTimers();
    try {
      const scope = { roster: { agents: [row], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
      let attempts = 0;
      const client = createLiveChatClient(
        () => scope,
        (path) => {
          if (path.includes("/questions")) return Promise.resolve({ open: [] });
          if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
          attempts += 1;
          if (attempts === 1) {
            return Promise.reject(new DOMException("The Chat request timed out.", "TimeoutError"));
          }
          return Promise.resolve(v4Page([
            v4Item({ item_id: "pub:1", seq: "1", rev: "1", kind: "assistant_message", payload: "Recovered after timeout" }),
          ]));
        },
        (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
        noAgentList,
      );
      renderHarness(client);
      await act(async () => {
        await Promise.resolve();
      });
      expect(attempts).toBe(1);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000);
        await Promise.resolve();
        // TanStack Query flushes subscriber notifications on a macrotask (setTimeout 0).
        await vi.advanceTimersByTimeAsync(10);
      });
      expect(attempts).toBe(2);
      expect(screen.getByTestId("loading").textContent).toBe("false");
      expect(screen.getByText("Recovered after timeout")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});
