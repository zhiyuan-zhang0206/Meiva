import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import { Composer } from "@/components/conversation/composer";
import { UnifiedComposerDock } from "@/components/conversation/dock/unified-composer-dock";
import { TimelineView } from "@/components/timeline";
import { withoutTimelineDuplicates } from "@/lib/agents/use-pending-messages";
import type { AgentStepsSnapshot, PendingQuestion } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";
import { createLiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent, TimelineItemV4, TimelinePageV4 } from "@/lib/transport/host/live-wire";
import { FakePage } from "@/lib/transport/tests/fake-page";
import { PageProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { deferred, type Deferred } from "@/test-support/deferred";
import { fakePagePort } from "@/test-support/page";

import { useLiveConversation } from "./view";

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
        pendingMessages={withoutTimelineDuplicates(conv.pendingMessages, conv.items)}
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
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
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
    );

    renderHarness(client);
    await waitFor(() => expect(screen.getByText("Initial reply")).toBeTruthy());
    expect(calls.some((p) => p.includes("/timeline?") && p.includes("limit=128"))).toBe(true);
    expect(calls.some((p) => p.includes("/stream?") && p.includes("after_rev=4"))).toBe(true);

    // 3-element rule: user message + collapsed sealed Worked block + assistant message
    expect(screen.getByText("Deploy v4")).toBeTruthy();
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked");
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

  it("reads the questions and the steps again when the stream names others than it holds", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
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
    );
    renderHarness(client, (next) => { conv = next; });
    const names = (ids: number[], at: string | null) =>
      act(() => emitFrame?.({ type: "questions_steps", open_question_ids: ids, steps_updated_at: at }));
    await waitFor(() => {
      expect(emitFrame).toBeDefined();
      expect(conv?.pendingQuestions.map((q) => q.id)).toEqual([1]);
      expect(conv?.steps).toBeDefined();
    });

    // What the page holds already is not read again.
    names([1], null);
    expect(reads).toEqual({ questions: 1, steps: 1 });

    open = [question(1), question(2)];
    names([1, 2], null);
    await waitFor(() => expect(conv?.pendingQuestions.map((q) => q.id)).toEqual([1, 2]));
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

  it("loads older pages with before_seq and renders Two-Layer system_note icons and peer sender badge", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
    const calls: string[] = [];

    const first = v4Page([
      v4Item({
        item_id: "n1", seq: "10", rev: "10", kind: "system_note", note_type: "peer_message",
        source: "agent:peer-1", payload: "Ping from peer",
        meta: { input_sender_label: "Worker", input_sender_alias: "7" },
      }),
      v4Item({
        item_id: "n2", seq: "11", rev: "11", kind: "system_note", note_type: "attach",
        note_harness: "meiva", payload: "Files attached",
      }),
      v4Item({
        item_id: "n3", seq: "12", rev: "12", kind: "system_note", note_type: "question_answer",
        source: "reply", payload: "Approved",
      }),
      v4Item({
        item_id: "pub:1", seq: "13", rev: "13", kind: "assistant_message", payload: "Done",
      }),
    ], { head_seq: "13", head_rev: "13", next_before_seq: "10" });

    const older = v4Page([
      v4Item({ item_id: "u0", seq: "5", rev: "5", kind: "user_message", source: "user", payload: "Earlier prompt" }),
    ], { head_seq: "13", head_rev: "13", next_before_seq: null });

    const client = createLiveChatClient(
      () => scope,
      (path) => {
        calls.push(path);
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("before_seq=10")) return Promise.resolve(older);
        if (path.includes("/timeline?")) return Promise.resolve(first);
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
    );

    renderHarness(client);
    await waitFor(() => expect(screen.getByText("Done")).toBeTruthy());

    // Open Work Block and verify Two-Layer system_note labels + peer sender badge
    fireEvent.click(screen.getByTestId("turn-toggle"));
    expect(screen.getByText("Peer message · Worker (#7)")).toBeTruthy();
    expect(screen.getByText("Attachment")).toBeTruthy();
    expect(screen.getByText("Question answer")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Peer message · Worker (#7)" }));
    expect(screen.getByTestId("peer-sender-badge").textContent).toBe("Worker (#7)");
    expect(screen.getByText("Ping from peer")).toBeTruthy();

    // Load older page with before_seq
    fireEvent.click(screen.getByRole("button", { name: "Older" }));
    await waitFor(() => expect(screen.getByText("Earlier prompt")).toBeTruthy());
    expect(calls.some((p) => p.includes("before_seq=10"))).toBe(true);
    expect(screen.getByTestId("has-more").textContent).toBe("false");
  });

  it("submits with hardcoded steer delivery and cancels active_turn_id", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
    const sentBodies: unknown[] = [];
    const client = createLiveChatClient(
      () => scope,
      (path, _signal, body) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) {
          return Promise.resolve(v4Page([], { active_turn_id: "turn-99", run_status: "running" }));
        }
        if (path.endsWith("/inbox")) {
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
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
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

  it("does not show foreground Working spinner while the agent is idle", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes("/questions")) return Promise.resolve({ open: [] });
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) {
          return Promise.resolve(v4Page([], { run_status: "idle" }));
        }
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
    );

    const { container } = renderHarness(client);
    await waitFor(() => expect(screen.getByTestId("loading").textContent).toBe("false"));
    expect(screen.getByTestId("run-status").textContent).toBe("idle");
    expect(container.querySelectorAll("[data-testid=working-ring]")).toHaveLength(0);
  });

  it("renders a pending user_message exclusively in the dock Pending tab until promoted to completed", async () => {
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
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
              { head_seq: "2", head_rev: "2", run_status: "running" },
            ),
          );
        }
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal, emit) => {
        emitFrame = emit;
        return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
      },
    );

    const { container } = renderHarness(client);
    await waitFor(() => expect(screen.getByTestId("dock-tab-pending")).toBeTruthy());
    expect(screen.getByTestId("composer-dock").dataset.composerDock).toBe("closed");
    fireEvent.click(screen.getByTestId("dock-tab-pending"));
    expect(screen.getByTestId("dock-panel-pending").textContent).toContain("Queued while working");
    expect([...container.querySelectorAll<HTMLElement>("[data-item-id]")].map((el) => el.dataset.itemId)).toEqual([
      "inbox:1",
    ]);

    act(() => {
      emitFrame?.({
        type: "item_upsert",
        rev: "3",
        delta_seq: 0,
        item: { ...pendingItem, seq: "4", rev: "3", status: "completed" },
      });
    });
    await waitFor(() => expect(screen.queryByTestId("dock-tab-pending")).toBeNull());
    expect([...container.querySelectorAll<HTMLElement>("[data-item-id]")].map((el) => el.dataset.itemId)).toEqual([
      "inbox:1",
      "inbox:55",
    ]);
  });

  it("derives canStop from active_turn_id and shows Send vs Stop in Composer", async () => {
    const idleAgent: LiveChatAgent = { ...row, agent: "0190a000-0000-7000-8000-000000450111", alias: "111" };
    const busyAgent: LiveChatAgent = { ...row, agent: "0190a000-0000-7000-8000-000000450222", alias: "222" };
    const scope = { roster: { agents: [idleAgent, busyAgent], unavailableHosts: [] } };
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
  const scope = { roster: { agents: [row], unavailableHosts: [] } };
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
        questions: conv?.pendingQuestions.map(({ id }) => id),
      }),
    };
  }

  it("shows the reply and no Working after a turn that started and ended meanwhile", async () => {
    const view = await mount();
    view.show(false);
    expect(view.streaming()).toBe(false);
    view.host.turn = "turn-1";
    view.host.rows.push(reply);
    view.host.turn = null;
    view.show(true);
    await waitFor(() => expect(view.shown()).toEqual({ rows: ["6*7?", "42"], working: false, stop: false, questions: [] }));
    expect(view.host.pages).toBe(1);
  });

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
    const scope = { roster: { agents: [row], unavailableHosts: [] } };
    const answers: { body: unknown; reply: Deferred<unknown> }[] = [];
    const client = createLiveChatClient(
      () => scope,
      (path, _signal, body) => {
        if (path.endsWith("/questions")) return Promise.resolve({ open: initialOpen });
        if (path.endsWith("/questions/answers")) {
          const reply = deferred<unknown>();
          answers.push({ body, reply });
          return reply.promise;
        }
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) return Promise.resolve(v4Page([]));
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
    );

    function QuestionHarness() {
      const conv = useLiveConversation(row, client);
      return (
        <UnifiedComposerDock
          agentId={row.agent}
          questions={conv.pendingQuestions}
          questionsFailed={conv.questionsFailed}
          answerQuestions={conv.answerQuestions}
          onQuestionsSettled={conv.refreshQuestions}
          onQuestionsChanged={conv.applyQuestions}
          questionFeedback={conv.questionFeedback}
          preservedDraftIds={conv.inFlightQuestionIds}
        />
      );
    }

    useStore.setState({ questionDrafts: {}, questionPanelCollapsed: {} });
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
      answers[0].reply.resolve({ agent: AGENT, operation_key: submitted.operation_key, inbox_id: 1 });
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

  it("shows cached open questions immediately on revisit under the 5-minute staleTime default", async () => {
    const agentA: LiveChatAgent = { ...row, agent: "0190a000-0000-7000-8000-000000452101", alias: "2101" };
    const agentB: LiveChatAgent = { ...row, agent: "0190a000-0000-7000-8000-000000450018", alias: "18" };
    const scope = { roster: { agents: [agentA, agentB], unavailableHosts: [] } };
    const client = createLiveChatClient(
      () => scope,
      (path) => {
        if (path.includes(agentA.agent) && path.endsWith("/questions")) {
          return Promise.resolve({ open: [q(1)] });
        }
        if (path.includes(agentB.agent) && path.endsWith("/questions")) {
          return Promise.resolve({ open: [] });
        }
        if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
        if (path.includes("/timeline?")) return Promise.resolve(v4Page([]));
        return Promise.reject(new Error(`unexpected ${path}`));
      },
      (_path, signal) => new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true })),
    );

    function SwitchHarness({ active }: { readonly active: LiveChatAgent }) {
      const conv = useLiveConversation(active, client);
      return (
        <UnifiedComposerDock
          key={active.agent}
          agentId={active.agent}
          questions={conv.pendingQuestions}
          questionsFailed={conv.questionsFailed}
          answerQuestions={conv.answerQuestions}
          onQuestionsSettled={conv.refreshQuestions}
          onQuestionsChanged={conv.applyQuestions}
        />
      );
    }

    useStore.setState({ questionDrafts: {}, questionPanelCollapsed: {} });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 5 * 60_000 } } });
    const renderView = (active: LiveChatAgent) => (
      <PageProvider page={port}>
        <WallClockProvider wallNow={() => Date.parse("2026-12-21T00:00:05Z")}>
          <QueryClientProvider client={qc}>
            <SwitchHarness active={active} />
          </QueryClientProvider>
        </WallClockProvider>
      </PageProvider>
    );

    const { rerender } = renderWithBrowser(renderView(agentA));
    await waitFor(() => expect(screen.getByText("Question 1")).toBeTruthy());

    rerender(renderView(agentB));
    await waitFor(() => expect(screen.queryByTestId("dock-tab-questions")).toBeNull());

    // Returning to #2101 must display the cached open question immediately without waiting for refetch.
    rerender(renderView(agentA));
    expect(screen.getByText("Question 1")).toBeTruthy();
  });
});
