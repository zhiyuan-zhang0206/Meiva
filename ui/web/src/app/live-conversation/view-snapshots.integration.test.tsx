import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it } from "vitest";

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

function makeAgent(
  chatView: NonNullable<LiveChatAgent["chat_view"]>,
  capabilities: {
    readonly workspaceFiles?: true;
    readonly activity?: true;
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
      submit: true,
      stop: false,
      ...(capabilities.workspaceFiles ? { workspace_files: true } : {}),
      ...(capabilities.activity ? { activity: true } : {}),
      set_chat_visibility: true,
      advance_chat_seen: true,
      mark_chat_unread: true,
      clear_chat_unread: true,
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
      source: "user", inbox_id: 1, user_facing: true, show_timestamp: true,
      payload: "Status check", body_state: "available", created_at: "2026-12-15T07:59:50Z", meta: {},
    },
    {
      seq: "11", rev: "11", item_id: "pub:11", kind: "assistant_message", status: "completed",
      user_facing: true, show_timestamp: true,
      payload: "Latest reply", body_state: "available", created_at: "2026-12-15T08:00:00Z", meta: {},
    },
  ],
};

interface ViewCall {
  readonly body: Record<string, unknown>;
  readonly reply: Deferred<unknown>;
}

function setupLiveHarness(
  initialView: NonNullable<LiveChatAgent["chat_view"]>,
  capabilities: {
    readonly workspaceFiles?: true;
    readonly activity?: true;
    readonly kind?: LiveChatAgent["kind"];
    readonly status?: LiveChatAgent["status"];
  } = {},
) {
  let serverAgents: LiveChatAgent[] = [makeAgent(initialView, capabilities)];
  const rosterQueue: Deferred<LiveChatAgent[]>[] = [];
  let autoRoster = true;
  const viewCalls: ViewCall[] = [];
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
      if (path.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) return Promise.resolve(replyPage);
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
        />
        <div data-testid="can-unhide">{String(Boolean(continuation?.unhide))}</div>
        <div data-testid="has-continuation">{String(Boolean(continuation))}</div>
        <div data-testid="can-read-document">{String(Boolean(continuation?.readDocument))}</div>
        <div data-testid="can-read-activity">{String(Boolean(continuation?.readActivity))}</div>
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

it("refreshes unread from the roster after mark_chat_unread", async () => {
  const initial = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-unread")).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Mark unread" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-manual-rev")).toBe("null");

  const confirmed = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "1" };
  harness.setServerView(confirmed);
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      chat_view: confirmed,
    });
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-unread")).toBe("true"));
  expect(view.getAttribute("data-manual-rev")).toBe("1");
});

it("preserves the roster while clear_chat_unread and advance_chat_seen are pending", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "4" };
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
  expect(view.getAttribute("data-unread")).toBe("true");
  expect(view.getAttribute("data-manual-rev")).toBe("4");
  expect(view.getAttribute("data-seen-seq")).toBe("5");

  const confirmed = { hidden: false, unread: false, seen_seq: "11", manual_unread_revision: null };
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

it("refreshes visibility from the roster after hide and unhide", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-hidden")).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Hide chat" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-hidden")).toBe("false");
  expect(screen.getByTestId("can-unhide").textContent).toBe("false");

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
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));
  expect(view.getAttribute("data-hidden")).toBe("true");
  expect(screen.getByTestId("can-unhide").textContent).toBe("true");

  harness.setServerView(initial);
  await act(async () => {
    harness.viewCalls[1].reply.resolve({
      agent: AGENT_ID,
      chat_view: initial,
    });
    await Promise.resolve();
  });
  await waitFor(() => expect(view.getAttribute("data-hidden")).toBe("false"));
});

it("preserves the roster on failure without triggering a useLiveReadState retry loop", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "4" };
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
  expect(view.getAttribute("data-unread")).toBe("true");
  expect(view.getAttribute("data-seen-seq")).toBe("5");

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

it("uses successive roster snapshots even when a receipt reports a different view", async () => {
  const baseline = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null };
  const confirmed = { hidden: false, unread: true, seen_seq: "5", manual_unread_revision: "1" };
  const harness = setupLiveHarness(baseline);
  const { queryClient } = renderWithProviders(
    <LiveChat client={harness.client}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-unread")).toBe("false"));
  const view = screen.getByTestId("agent-view");

  // 1. Start a manual roster poll and keep it pending while POST is in flight.
  harness.setAutoRoster(false);
  void queryClient.invalidateQueries({ queryKey: ["live-chat", "roster"] });
  await waitFor(() => expect(harness.rosterQueue).toHaveLength(1));

  fireEvent.click(screen.getByRole("button", { name: "Mark unread" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));
  expect(view.getAttribute("data-unread")).toBe("false");

  // An uncanceled roster read can finish while the POST is pending.
  await act(async () => {
    harness.rosterQueue[0].resolve([makeAgent(baseline)]);
    await Promise.resolve();
  });
  expect(view.getAttribute("data-unread")).toBe("false");

  // 2. POST settles with confirmed; invalidateRoster triggers a new poll that returns stale baseline.
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      chat_view: confirmed,
    });
    await Promise.resolve();
  });
  await waitFor(() => expect(harness.rosterQueue).toHaveLength(2));

  await act(async () => {
    harness.rosterQueue[1].resolve([makeAgent(baseline)]);
    await Promise.resolve();
  });
  await waitFor(() => expect(view.getAttribute("data-unread")).toBe("false"));
  expect(view.getAttribute("data-manual-rev")).toBe("null");

  // 3. Next poll returns genuinely new server state (e.g. another client advanced seen_seq / cleared).
  const newerServer = { hidden: false, unread: false, seen_seq: "20", manual_unread_revision: null };
  void queryClient.invalidateQueries({ queryKey: ["live-chat", "roster"] });
  await waitFor(() => expect(harness.rosterQueue).toHaveLength(3));
  await act(async () => {
    harness.rosterQueue[2].resolve([makeAgent(newerServer)]);
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-seen-seq")).toBe("20"));
  expect(view.getAttribute("data-unread")).toBe("false");
});

it("keeps continuation available and omits readDocument/readActivity unless capabilities are granted", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_seq: "5", manual_unread_revision: null };
  const withoutCaps = setupLiveHarness(initial);
  const view = renderWithProviders(
    <LiveChat client={withoutCaps.client}>
      <withoutCaps.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("can-read-document").textContent).toBe("false");
  expect(screen.getByTestId("can-read-activity").textContent).toBe("false");
  view.unmount();

  const withCaps = setupLiveHarness(initial, { workspaceFiles: true, activity: true });
  renderWithProviders(
    <LiveChat client={withCaps.client}>
      <withCaps.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("can-read-document").textContent).toBe("true");
  expect(screen.getByTestId("can-read-activity").textContent).toBe("true");
});

it("uses the roster run status for external and managed agents", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_seq: "11", manual_unread_revision: null };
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
