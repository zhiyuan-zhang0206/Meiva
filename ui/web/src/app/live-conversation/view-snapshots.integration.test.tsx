import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it } from "vitest";

import { AgentSidebar } from "@/components/agent-sidebar";
import { ApiError } from "@/lib/transport/api";
import { createLiveChatClient } from "@/lib/transport/host/live";
import type { LiveChatAgent, TimelinePageV4 } from "@/lib/transport/host/live-wire";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";
import { deferred, type Deferred } from "@/test-support/deferred";
import { resetTransport } from "@/lib/transport/tests/fake-api";
import { renderWithProviders } from "@/test-support/render";

import { LiveChat } from "./index";

const AGENT_ID = "0190a000-0000-7000-8000-000000000001" as const;
const SECOND_AGENT_ID = "0190a000-0000-7000-8000-000000000002" as const;

function makeAgent(
  chatView: NonNullable<LiveChatAgent["chat_view"]>,
  capabilities: {
    readonly workspaceFiles?: true;
    readonly kind?: LiveChatAgent["kind"];
    readonly status?: LiveChatAgent["status"];
  } = {},
): LiveChatAgent {
  return {
    agent: AGENT_ID,
    alias: "42",
    node: "mini",
    harness: capabilities.kind === "external" ? "antigravity" : "claude_code",
    ...(capabilities.kind !== undefined ? { kind: capabilities.kind } : {}),
    ...(capabilities.status !== undefined ? { status: capabilities.status } : {}),
    capabilities: {
      stop: false,
      ...(capabilities.workspaceFiles ? { workspace_files: true } : {}),
    },
    chat_view: chatView,
  };
}

const replyPage: TimelinePageV4 = {
  head_seq: "11",
  head_rev: "11",
  next_before_seq: null,
  next_after_seq: null,
  active_turn_id: null,
  run_status: "idle",
  server_now: "2026-12-15T08:00:00Z",
  items: [
    {
      seq: "1", rev: "1", item_id: "inbox:1", kind: "user_message", status: "completed",
      source: "user", inbox_id: 1, show_timestamp: true,
      payload: "Status check", body_state: "available", created_at: "2026-12-15T07:59:50Z", meta: {},
    },
    {
      seq: "11", rev: "11", item_id: "pub:11", kind: "assistant_message", status: "completed",
      show_timestamp: true,
      payload: "Latest reply", body_state: "available", created_at: "2026-12-15T08:00:00Z", meta: { reply_mode: "naive" },
    },
  ],
};

// The newest page of an Agent whose last visible reply is older than the page: only hidden
// narration and projection notices remain at the tail.
const hiddenTailPage: TimelinePageV4 = {
  ...replyPage,
  head_seq: "327",
  head_rev: "327",
  next_before_seq: "200",
  items: Array.from({ length: 128 }, (_, index) => {
    const seq = String(200 + index);
    return index % 2
      ? {
        seq, rev: seq, item_id: `hidden:${seq}`, kind: "assistant_message" as const, status: "completed" as const,
        show_timestamp: true, payload: "MEIVA_HIDE_FROM_USER\nwork", body_state: "available" as const,
        created_at: "2026-12-15T08:00:00Z", meta: { reply_mode: "prefix" as const },
      }
      : {
        seq, rev: seq, item_id: `gap:${seq}`, kind: "system_note" as const, status: "failed" as const,
        note_type: "platform_notice", source: "projection_gap", show_timestamp: true,
        payload: "Closed record contradicts its canonical turn projection", body_state: "available" as const,
        created_at: "2026-12-15T08:00:00Z", meta: {},
      };
  }),
};

interface ViewCall {
  readonly body: Record<string, unknown>;
  readonly reply: Deferred<unknown>;
}

function setupLiveHarness(
  initialView: NonNullable<LiveChatAgent["chat_view"]>,
  capabilities: {
    readonly workspaceFiles?: true;
    readonly kind?: LiveChatAgent["kind"];
    readonly status?: LiveChatAgent["status"];
  } = {},
  page: TimelinePageV4 = replyPage,
) {
  let serverAgents: LiveChatAgent[] = [makeAgent(initialView, capabilities)];
  const rosterQueue: Deferred<LiveChatAgent[]>[] = [];
  let autoRoster = true;
  const viewCalls: ViewCall[] = [];
  const answerCalls: ViewCall[] = [];
  const scope = { roster: null };

  const client = createLiveChatClient(
    () => scope,
    (path, _signal, body) => {
      if (path.startsWith("/api/chat/live/agents")) {
        if (!autoRoster) {
          const d = deferred<LiveChatAgent[]>();
          rosterQueue.push(d);
          return d.promise.then((rows) => ({ agents: rows, unavailable_hosts: [] }));
        }
        return Promise.resolve({ agents: serverAgents, unavailable_hosts: [] });
      }
      if (path.endsWith("/view")) {
        const reply = deferred<unknown>();
        viewCalls.push({ body: body as Record<string, unknown>, reply });
        return reply.promise;
      }
      if (path.endsWith("/questions/answers")) {
        const reply = deferred<unknown>();
        answerCalls.push({ body: body as Record<string, unknown>, reply });
        return reply.promise;
      }
      if (path.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) return Promise.resolve(page);
      throw new Error(`Unexpected request: ${path}`);
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  function Surface({ onUpdateError }: { readonly onUpdateError?: (error: unknown) => void }) {
    const live = useLiveChatView();
    const row = live?.agents[0];
    const continuation = live?.continuation;
    return (
      <div>
        <div
          data-testid="agent-view"
          data-status={row?.status ?? ""}
          data-unread={String(row?.chat_view?.unread ?? "")}
          data-hidden={String(row?.chat_view?.hidden ?? "")}
          data-seen-seq={row?.chat_view?.seen_seq ?? ""}
          data-manual-rev={row?.chat_view?.manual_unread_revision ?? "null"}
          data-open-question={String(row?.chat_view?.has_open_question ?? "")}
        />
        <button
          type="button"
          onClick={() => {
            void continuation?.answerQuestions?.({ expected_ids: [1], results: [{ id: 1 }] }, "answer-1")
              .catch((err: unknown) => onUpdateError?.(err));
          }}
        >
          Answer
        </button>
        <div data-testid="can-unhide">{String(Boolean(continuation?.unhide))}</div>
        <div data-testid="has-continuation">{String(Boolean(continuation))}</div>
        <div data-testid="can-read-document">{String(Boolean(continuation?.readDocument))}</div>
        <button
          type="button"
          onClick={() => {
            void live?.updateView?.(AGENT_ID, { action: "mark_chat_unread" }).catch((err: unknown) => {
              onUpdateError?.(err);
            });
          }}
        >
          Mark unread
        </button>
        <button
          type="button"
          onClick={() => {
            void live?.updateView?.(AGENT_ID, { action: "set_chat_visibility", hidden: true }).catch((err: unknown) => {
              onUpdateError?.(err);
            });
          }}
        >
          Hide chat
        </button>
        {continuation?.unhide && (
          <button type="button" onClick={continuation.unhide}>
            Unhide chat
          </button>
        )}
        <button type="button" onClick={() => continuation?.onReadingTail?.(true)}>
          Read tail
        </button>
        <button type="button" onClick={() => continuation?.onReadingTail?.(false)}>
          Leave tail
        </button>
      </div>
    );
  }

  return {
    client,
    viewCalls,
    answerCalls,
    rosterQueue,
    setAutoRoster: (enabled: boolean) => {
      autoRoster = enabled;
    },
    setServerView: (chatView: NonNullable<LiveChatAgent["chat_view"]>) => {
      serverAgents = [makeAgent(chatView)];
    },
    Surface,
  };
}

let previousActiveId: ReturnType<typeof useStore.getState>["activeId"];

beforeEach(() => {
  resetTransport();
  previousActiveId = useStore.getState().activeId;
  useStore.setState({ activeId: null, toast: null });
});

afterEach(() => {
  useStore.getState().setActiveId(previousActiveId);
  useStore.setState({ toast: null });
});

it("applies mark_chat_unread optimistically at 0ms and rolls back on failure", async () => {
  const initial = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false };
  const harness = setupLiveHarness(initial);
  const errors: unknown[] = [];
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface onUpdateError={(err) => errors.push(err)} />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-unread")).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Mark unread" }));
  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("true");
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));

  const confirmed = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "1", has_open_question: false };
  harness.setServerView(confirmed);
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      chat_view: confirmed,
    });
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-manual-rev")).toBe("1"));
  expect(view.getAttribute("data-unread")).toBe("true");

  // Trigger a mark_chat_unread that fails from a clean baseline and verify rollback.
  const rollbackHarness = setupLiveHarness(initial);
  const rollbackErrors: unknown[] = [];
  const view2 = renderWithProviders(
    <LiveChat client={rollbackHarness.client}>
      <rollbackHarness.Surface onUpdateError={(err) => rollbackErrors.push(err)} />
    </LiveChat>,
    { wallNow: Date.now },
  );
  await waitFor(() => expect(view2.getAllByTestId("agent-view")[1].getAttribute("data-unread")).toBe("false"));
  fireEvent.click(view2.getAllByRole("button", { name: "Mark unread" })[1]);
  expect(view2.getAllByTestId("agent-view")[1].getAttribute("data-unread")).toBe("true");
  await waitFor(() => expect(rollbackHarness.viewCalls).toHaveLength(1));
  await act(async () => {
    rollbackHarness.viewCalls[0].reply.reject(new ApiError(500, "Server error"));
    await Promise.resolve();
  });
  await waitFor(() => expect(rollbackErrors).toHaveLength(1));
  expect(view2.getAllByTestId("agent-view")[1].getAttribute("data-unread")).toBe("false");
});

it("applies clear_chat_unread and advance_chat_seen optimistically and rolls back on failure without looping", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "4", has_open_question: false };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-seen-seq")).toBe("5"));
  await waitFor(() => expect(screen.getByTestId("can-unhide").textContent).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));
  expect(harness.viewCalls.map(({ body }) => body)).toEqual([
    { action: "clear_chat_unread", observed_revision: "4" },
    { action: "advance_chat_seen", up_to_seq: "11" },
  ]);

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-manual-rev")).toBe("null");
  expect(view.getAttribute("data-seen-seq")).toBe("11");

  const confirmed = { hidden: false, unread: false, seen_seq: "11", manual_unread_revision: null, has_open_question: false };
  harness.setServerView(confirmed);
  await act(async () => {
    for (const call of harness.viewCalls) {
      call.reply.resolve({
        agent: AGENT_ID,
        operation_key: call.body.operation_key,
        chat_view: confirmed,
      });
    }
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-unread")).toBe("false"));
  expect(view.getAttribute("data-seen-seq")).toBe("11");
});

it("reading a tail of only hidden work and notices advances seen to the tail and clears unread", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: null, has_open_question: false };
  const harness = setupLiveHarness(initial, {}, hiddenTailPage);
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));
  expect(harness.viewCalls[0].body).toEqual({ action: "advance_chat_seen", up_to_seq: "327" });
  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-seen-seq")).toBe("327");
});

it("applies hide and unhide optimistically at 0ms and rolls back on failure", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-hidden")).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Hide chat" }));
  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-hidden")).toBe("true");
  expect(screen.getByTestId("can-unhide").textContent).toBe("true");
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));

  const hiddenConfirmed = { ...initial, hidden: true };
  harness.setServerView(hiddenConfirmed);
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      chat_view: hiddenConfirmed,
    });
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-hidden")).toBe("true"));
  fireEvent.click(screen.getByRole("button", { name: "Unhide chat" }));
  expect(view.getAttribute("data-hidden")).toBe("false");
  expect(screen.getByTestId("can-unhide").textContent).toBe("false");
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));

  await act(async () => {
    harness.viewCalls[1].reply.reject(new ApiError(500, "Server error"));
    await Promise.resolve();
  });
  await waitFor(() => expect(view.getAttribute("data-hidden")).toBe("true"));
  expect(screen.getByTestId("can-unhide").textContent).toBe("true");
  expect(useStore.getState().toast).toContain("Server error");
});

it("rolls back optimistic read state on failure without triggering a useLiveReadState retry loop", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "4", has_open_question: false };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-seen-seq")).toBe("5"));
  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-seen-seq")).toBe("11");

  await act(async () => {
    for (const call of harness.viewCalls) {
      call.reply.reject(new ApiError(500, "Server error"));
    }
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-unread")).toBe("true"));
  expect(view.getAttribute("data-seen-seq")).toBe("5");
  expect(view.getAttribute("data-manual-rev")).toBe("4");

  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 25));
  });
  expect(harness.viewCalls).toHaveLength(2);
});

it("prevents stale in-flight roster polls from flickering optimistic mark_chat_unread back and converges on post-settle polls", async () => {
  const baseline = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false };
  const confirmed = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "1", has_open_question: false };
  const harness = setupLiveHarness(baseline);
  const { queryClient } = renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-unread")).toBe("false"));
  const view = screen.getByTestId("agent-view");

  // 1. Start a roster poll and keep it pending while POST is in flight.
  harness.setAutoRoster(false);
  void queryClient.invalidateQueries({ queryKey: ["live-chat", "roster"] });
  await waitFor(() => expect(harness.rosterQueue).toHaveLength(1));

  fireEvent.click(screen.getByRole("button", { name: "Mark unread" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));
  expect(view.getAttribute("data-unread")).toBe("true");

  // A stale poll finishing while POST is pending cannot overwrite optimistic state.
  await act(async () => {
    harness.rosterQueue[0].resolve([makeAgent(baseline)]);
    await Promise.resolve();
  });
  expect(view.getAttribute("data-unread")).toBe("true");

  // 2. POST settles with confirmed; trigger post-settle poll returning genuinely new server state.
  const newerServer = { hidden: false, unread: false, seen_seq: "20", manual_unread_revision: null, has_open_question: false };
  harness.setServerView(newerServer);
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      chat_view: confirmed,
    });
    await Promise.resolve();
  });
  await waitFor(() => expect(harness.rosterQueue).toHaveLength(2));
  expect(view.getAttribute("data-unread")).toBe("true");
  expect(view.getAttribute("data-manual-rev")).toBe("1");

  await act(async () => {
    harness.rosterQueue[1].resolve([makeAgent(newerServer)]);
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-seen-seq")).toBe("20"));
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-manual-rev")).toBe("null");
});

it("clears unread at 0ms when clicking unselected agents, deduplicates clear_chat_unread, and does not flash back on switch", async () => {
  const manualAgent: LiveChatAgent = {
    ...makeAgent({ hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "4", has_open_question: false }),
    agent: AGENT_ID,
    alias: "42",
  };
  const autoAgent: LiveChatAgent = {
    ...makeAgent({ hidden: false, unread: true, seen_seq: "5", manual_unread_revision: null, has_open_question: false }),
    agent: SECOND_AGENT_ID,
    alias: "43",
  };
  const viewCalls: ViewCall[] = [];
  const scope = { roster: null };
  const client = createLiveChatClient(
    () => scope,
    (path, _signal, body) => {
      if (path.startsWith("/api/chat/live/agents")) {
        return Promise.resolve({ agents: [manualAgent, autoAgent], unavailable_hosts: [] });
      }
      if (path.endsWith("/view")) {
        const reply = deferred<unknown>();
        viewCalls.push({ body: body as Record<string, unknown>, reply });
        return reply.promise;
      }
      if (path.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) return Promise.resolve(replyPage);
      throw new Error(`Unexpected request: ${path}`);
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  function SidebarHarness() {
    const live = useLiveChatView();
    return (
      <>
        <AgentSidebar liveAgents={live?.agents} isLoading={false} />
        <button type="button" onClick={() => live?.continuation?.onReadingTail?.(true)}>
          Read tail
        </button>
      </>
    );
  }

  renderWithProviders(
    <LiveChat client={client}>
      <SidebarHarness />
    </LiveChat>,
    { wallNow: Date.now },
  );

  const row42 = await screen.findByRole("button", { name: "#42" });
  const row43 = screen.getByRole("button", { name: "#43" });
  expect(screen.getAllByTestId("attention-bar")).toHaveLength(2);

  // Clicking unselected manual-unread agent #42 clears its orange bar at 0ms with a single POST.
  fireEvent.click(row42);
  expect(screen.getAllByTestId("attention-bar")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(viewCalls.length).toBeGreaterThanOrEqual(1));
  expect(viewCalls.filter(({ body }) => body.action === "clear_chat_unread")).toHaveLength(1);

  // Clicking unselected auto-unread agent #43 clears its orange bar at 0ms.
  fireEvent.click(row43);
  expect(screen.queryAllByTestId("attention-bar")).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(viewCalls.some(({ body }) => body.action === "advance_chat_seen")).toBe(true));

  // Switching back to #42 while advance_chat_seen for #43 is in-flight does not flash #43 back.
  fireEvent.click(row42);
  expect(screen.queryAllByTestId("attention-bar")).toHaveLength(0);
});

it("keeps settled clear_chat_unread and advance_chat_seen active when an unrelated field updates in a stale poll", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "4", has_open_question: false };
  const harness = setupLiveHarness(initial);
  const { queryClient } = renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-seen-seq")).toBe("5"));
  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));

  harness.setAutoRoster(false);
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      chat_view: { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: null, has_open_question: false },
    });
    harness.viewCalls[1].reply.resolve({
      agent: AGENT_ID,
      chat_view: { hidden: false, unread: false, seen_seq: "11", manual_unread_revision: null, has_open_question: false },
    });
    await Promise.resolve();
  });

  // Deliver a poll where unrelated `hidden` changed while `seen_seq` and `manual_unread_revision` remain stale.
  await waitFor(() => expect(harness.rosterQueue.length).toBeGreaterThanOrEqual(1));
  await act(async () => {
    harness.rosterQueue[harness.rosterQueue.length - 1].resolve([
      makeAgent({ hidden: true, unread: true, seen_seq: "5", manual_unread_revision: "4", has_open_question: false }),
    ]);
    await Promise.resolve();
  });

  const view = screen.getByTestId("agent-view");
  await waitFor(() => expect(view.getAttribute("data-hidden")).toBe("true"));
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-seen-seq")).toBe("11");
  expect(view.getAttribute("data-manual-rev")).toBe("null");

  // Once the server catches up, state converges cleanly.
  const nextIdx = harness.rosterQueue.length;
  void queryClient.invalidateQueries({ queryKey: ["live-chat", "roster"] });
  await waitFor(() => expect(harness.rosterQueue.length).toBeGreaterThan(nextIdx));
  await act(async () => {
    harness.rosterQueue[nextIdx].resolve([
      makeAgent({ hidden: true, unread: false, seen_seq: "11", manual_unread_revision: null, has_open_question: false }),
    ]);
    await Promise.resolve();
  });
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-seen-seq")).toBe("11");
});

it("clears unread at 0ms when picking an unselected agent from SearchOverlay", async () => {
  const manualAgent: LiveChatAgent = {
    ...makeAgent({ hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "4", has_open_question: false }),
    agent: AGENT_ID,
    alias: "42",
  };
  const viewCalls: ViewCall[] = [];
  const scope = { roster: null };
  const client = createLiveChatClient(
    () => scope,
    (path, _signal, body) => {
      if (path.startsWith("/api/chat/live/agents")) {
        return Promise.resolve({ agents: [manualAgent], unavailable_hosts: [] });
      }
      if (path.endsWith("/view")) {
        const reply = deferred<unknown>();
        viewCalls.push({ body: body as Record<string, unknown>, reply });
        return reply.promise;
      }
      if (path.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) return Promise.resolve(replyPage);
      throw new Error(`Unexpected request: ${path}`);
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  function SidebarHarness() {
    const live = useLiveChatView();
    return <AgentSidebar liveAgents={live?.agents} isLoading={false} />;
  }

  renderWithProviders(
    <LiveChat client={client}>
      <SidebarHarness />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await screen.findByRole("button", { name: "#42" });
  expect(screen.getAllByTestId("attention-bar")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Search agents" }));
  const searchButtons = screen.getAllByRole("button", { name: "#42" });
  fireEvent.click(searchButtons[searchButtons.length - 1]);

  expect(screen.queryAllByTestId("attention-bar")).toHaveLength(0);
  await waitFor(() => expect(viewCalls).toHaveLength(1));
  expect(viewCalls[0].body).toEqual({ action: "clear_chat_unread", observed_revision: "4" });
});

it("keeps continuation available and omits readDocument unless the workspace grants it", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false };
  const withoutCaps = setupLiveHarness(initial);
  const view = renderWithProviders(
    <LiveChat client={withoutCaps.client}>
      <withoutCaps.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("can-read-document").textContent).toBe("false");
  view.unmount();

  const withCaps = setupLiveHarness(initial, { workspaceFiles: true });
  renderWithProviders(
    <LiveChat client={withCaps.client}>
      <withCaps.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("can-read-document").textContent).toBe("true");
});

it("uses the roster run status for external and managed agents", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_seq: "11", manual_unread_revision: null, has_open_question: false };
  const extHarness = setupLiveHarness(initial, { kind: "external", status: "running" });
  const extView = renderWithProviders(
    <LiveChat client={extHarness.client}>
      <extHarness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("agent-view").getAttribute("data-status")).toBe("running");
  extView.unmount();

  const clusterHarness = setupLiveHarness(initial, { kind: "cluster", status: "running" });
  renderWithProviders(
    <LiveChat client={clusterHarness.client}>
      <clusterHarness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("agent-view").getAttribute("data-status")).toBe("running");
});

it("commits agent rename optimistically at 0ms, resists stale roster polls, and rolls back on error", async () => {
  let serverLabel: string | undefined = "Old Name";
  const rosterQueue: Deferred<LiveChatAgent[]>[] = [];
  let autoRoster = true;
  const labelCalls: { body: Record<string, unknown>; reply: Deferred<unknown> }[] = [];
  const scope = { roster: null };
  const rowFor = (): LiveChatAgent => ({
    ...makeAgent({ hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null, has_open_question: false }),
    label: serverLabel,
  });

  const client = createLiveChatClient(
    () => scope,
    (path, _signal, body) => {
      if (path.startsWith("/api/chat/live/agents")) {
        if (!autoRoster) {
          const d = deferred<LiveChatAgent[]>();
          rosterQueue.push(d);
          return d.promise.then((rows) => ({ agents: rows, unavailable_hosts: [] }));
        }
        return Promise.resolve({ agents: [rowFor()], unavailable_hosts: [] });
      }
      if (path.endsWith("/label")) {
        const reply = deferred<unknown>();
        labelCalls.push({ body: body as Record<string, unknown>, reply });
        return reply.promise;
      }
      throw new Error(`Unexpected request: ${path}`);
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  const errors: unknown[] = [];
  function RenameHarness() {
    const live = useLiveChatView();
    return (
      <>
        <AgentSidebar liveAgents={live?.agents} isLoading={false} />
        <button
          type="button"
          onClick={() => {
            void live?.setLabel?.(AGENT_ID, "New Name").catch((err: unknown) => errors.push(err));
          }}
        >
          Rename to New
        </button>
        <button
          type="button"
          onClick={() => {
            void live?.setLabel?.(AGENT_ID, "").catch((err: unknown) => errors.push(err));
          }}
        >
          Clear label
        </button>
      </>
    );
  }

  const { queryClient } = renderWithProviders(
    <LiveChat client={client}>
      <RenameHarness />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await screen.findByRole("button", { name: "#42 · Old Name" });

  // Hold an in-flight roster poll with the old label while renaming.
  autoRoster = false;
  void queryClient.invalidateQueries({ queryKey: ["live-chat", "roster"] });
  await waitFor(() => expect(rosterQueue).toHaveLength(1));

  fireEvent.click(screen.getByRole("button", { name: "Rename to New" }));
  expect(screen.getByRole("button", { name: "#42 · New Name" })).toBeTruthy();
  await waitFor(() => expect(labelCalls).toHaveLength(1));
  expect(labelCalls[0].body).toEqual({ label: "New Name" });

  // Stale poll returning "Old Name" does not snap the row back.
  await act(async () => {
    rosterQueue[0].resolve([rowFor()]);
    await Promise.resolve();
  });
  expect(screen.getByRole("button", { name: "#42 · New Name" })).toBeTruthy();

  serverLabel = "New Name";
  await act(async () => {
    labelCalls[0].reply.resolve({ agent: AGENT_ID, label: "New Name" });
    await Promise.resolve();
  });
  await waitFor(() => expect(rosterQueue).toHaveLength(2));
  await act(async () => {
    rosterQueue[1].resolve([rowFor()]);
    await Promise.resolve();
  });
  expect(screen.getByRole("button", { name: "#42 · New Name" })).toBeTruthy();

  // Clearing the label updates immediately and rolls back on failure.
  fireEvent.click(screen.getByRole("button", { name: "Clear label" }));
  expect(screen.getByRole("button", { name: "#42" })).toBeTruthy();
  await waitFor(() => expect(labelCalls).toHaveLength(2));
  expect(labelCalls[1].body).toEqual({ label: "" });

  await act(async () => {
    labelCalls[1].reply.reject(new ApiError(500, "Server error"));
    await Promise.resolve();
  });
  await waitFor(() => expect(errors).toHaveLength(1));
  expect(screen.getByRole("button", { name: "#42 · New Name" })).toBeTruthy();
});

it("drops the open question as soon as it is answered, and brings it back when the answer fails", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_seq: "11", manual_unread_revision: null, has_open_question: true };
  const harness = setupLiveHarness(initial);
  const errors: unknown[] = [];
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface onUpdateError={(err) => errors.push(err)} />
    </LiveChat>,
    { wallNow: Date.now },
  );
  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  const view = screen.getByTestId("agent-view");

  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  expect(view.getAttribute("data-open-question")).toBe("false");
  await waitFor(() => expect(harness.answerCalls).toHaveLength(1));
  await act(async () => {
    harness.answerCalls[0].reply.reject(new ApiError(500, "Server error"));
    await Promise.resolve();
  });
  await waitFor(() => expect(errors).toHaveLength(1));
  expect(view.getAttribute("data-open-question")).toBe("true");
});
