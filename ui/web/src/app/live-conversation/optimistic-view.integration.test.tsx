import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it } from "vitest";

import { ApiError } from "@/lib/transport/api";
import { createLiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";
import { deferred, type Deferred } from "@/test-support/deferred";
import { resetTransport, transport } from "@/test-support/fake-api";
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
    generation: 0,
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

const replyTurn: LiveTurn = {
  inbox_id: 1,
  inbox_id_decimal: "1",
  generation: 0,
  input: "Status check",
  input_source: "operator",
  status: "completed",
  reply: "Latest reply",
  reply_created_at: "2026-12-15T08:00:00Z",
  publication_id_decimal: "11",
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
  const scope: { liveAgents: Map<typeof AGENT_ID, LiveChatAgent> } = { liveAgents: new Map() };

  const client = createLiveChatClient(
    () => scope,
    (path, _signal, body) => {
      if (path === "/api/chat/live/agents") {
        if (!autoRoster) {
          const d = deferred<LiveChatAgent[]>();
          rosterQueue.push(d);
          return d.promise.then((rows) => ({ agents: rows }));
        }
        return Promise.resolve({ agents: serverAgents });
      }
      if (path.includes("/view?")) {
        const reply = deferred<unknown>();
        viewCalls.push({ body: body as Record<string, unknown>, reply });
        return reply.promise;
      }
      if (path.includes("/questions?")) return Promise.resolve({ open: [] });
      if (path.includes("/steps?")) return Promise.resolve({ steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) return Promise.resolve({ entries: [replyTurn], next_before_id: null });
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
          data-seen-id={row?.chat_view?.seen_id ?? ""}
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
  transport.newOperationKey.mockImplementation(() => crypto.randomUUID());
  previousActiveId = useStore.getState().activeId;
  useStore.setState({ activeId: null, toast: null });
});

afterEach(() => {
  useStore.getState().setActiveId(previousActiveId);
  useStore.setState({ toast: null });
});

it("applies optimistic mark_chat_unread at 0ms while POST is pending and settles on receipt", async () => {
  const initial = { hidden: false, unread: false, seen_id: "5", manual_unread_revision: null };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client} getJournal={() => null}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-unread")).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Mark unread" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("true");
  expect(view.getAttribute("data-manual-rev")).toBe("null");

  const confirmed = { hidden: false, unread: true, seen_id: "5", manual_unread_revision: "1" };
  harness.setServerView(confirmed);
  const opKey = harness.viewCalls[0].body.operation_key as string;
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      generation: 0,
      operation_key: opKey,
      chat_view: confirmed,
    });
    await Promise.resolve();
  });

  expect(view.getAttribute("data-unread")).toBe("true");
  expect(view.getAttribute("data-manual-rev")).toBe("1");
});

it("applies optimistic clear_chat_unread and advance_chat_seen at 0ms while POSTs are pending", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_id: "5", manual_unread_revision: "4" };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client} getJournal={() => null}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-seen-id")).toBe("5"));
  await waitFor(() => expect(screen.getByTestId("can-unhide").textContent).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-manual-rev")).toBe("null");
  expect(view.getAttribute("data-seen-id")).toBe("11");

  const confirmed = { hidden: false, unread: false, seen_id: "11", manual_unread_revision: null };
  harness.setServerView(confirmed);
  await act(async () => {
    for (const call of harness.viewCalls) {
      call.reply.resolve({
        agent: AGENT_ID,
        generation: 0,
        operation_key: call.body.operation_key,
        chat_view: confirmed,
      });
    }
    await Promise.resolve();
  });

  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-seen-id")).toBe("11");
});

it("applies optimistic hide and unhide at 0ms while POST is pending", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_id: "5", manual_unread_revision: null };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client} getJournal={() => null}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-hidden")).toBe("false"));

  fireEvent.click(screen.getByRole("button", { name: "Hide chat" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(1));

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-hidden")).toBe("true");
  expect(screen.getByTestId("can-unhide").textContent).toBe("true");

  const hiddenConfirmed = { ...initial, hidden: true };
  harness.setServerView(hiddenConfirmed);
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      generation: 0,
      operation_key: harness.viewCalls[0].body.operation_key,
      chat_view: hiddenConfirmed,
    });
    await Promise.resolve();
  });

  fireEvent.click(screen.getByRole("button", { name: "Unhide chat" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));
  expect(view.getAttribute("data-hidden")).toBe("false");
  expect(screen.getByTestId("can-unhide").textContent).toBe("false");

  harness.setServerView(initial);
  await act(async () => {
    harness.viewCalls[1].reply.resolve({
      agent: AGENT_ID,
      generation: 0,
      operation_key: harness.viewCalls[1].body.operation_key,
      chat_view: initial,
    });
    await Promise.resolve();
  });
  expect(view.getAttribute("data-hidden")).toBe("false");
});

it("rolls back cleanly on failure without triggering a useLiveReadState retry loop", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: true, seen_id: "5", manual_unread_revision: "4" };
  const harness = setupLiveHarness(initial);
  renderWithProviders(
    <LiveChat client={harness.client} getJournal={() => null}>
      <harness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("agent-view").getAttribute("data-seen-id")).toBe("5"));
  fireEvent.click(screen.getByRole("button", { name: "Read tail" }));
  await waitFor(() => expect(harness.viewCalls).toHaveLength(2));

  const view = screen.getByTestId("agent-view");
  expect(view.getAttribute("data-unread")).toBe("false");
  expect(view.getAttribute("data-seen-id")).toBe("11");

  await act(async () => {
    for (const call of harness.viewCalls) {
      call.reply.reject(new ApiError(500, "Server error"));
    }
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-unread")).toBe("true"));
  expect(view.getAttribute("data-seen-id")).toBe("5");
  expect(view.getAttribute("data-manual-rev")).toBe("4");

  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 25));
  });
  expect(harness.viewCalls).toHaveLength(2);
});

it("avoids flicker on stale roster polls while in-flight and after settlement, but accepts genuinely new server state", async () => {
  const baseline = { hidden: false, unread: false, seen_id: "5", manual_unread_revision: null };
  const confirmed = { hidden: false, unread: true, seen_id: "5", manual_unread_revision: "1" };
  const harness = setupLiveHarness(baseline);
  const { queryClient } = renderWithProviders(
    <LiveChat client={harness.client} getJournal={() => null}>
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
  expect(view.getAttribute("data-unread")).toBe("true");

  // Older poll resolves with baseline while POST is still pending -> stays unread (no flicker).
  await act(async () => {
    harness.rosterQueue[0].resolve([makeAgent(baseline)]);
    await Promise.resolve();
  });
  expect(view.getAttribute("data-unread")).toBe("true");

  // 2. POST settles with confirmed; invalidateRoster triggers a new poll that returns stale baseline.
  await act(async () => {
    harness.viewCalls[0].reply.resolve({
      agent: AGENT_ID,
      generation: 0,
      operation_key: harness.viewCalls[0].body.operation_key,
      chat_view: confirmed,
    });
    await Promise.resolve();
  });
  await waitFor(() => expect(harness.rosterQueue).toHaveLength(2));

  await act(async () => {
    harness.rosterQueue[1].resolve([makeAgent(baseline)]);
    await Promise.resolve();
  });
  expect(view.getAttribute("data-unread")).toBe("true");
  expect(view.getAttribute("data-manual-rev")).toBe("1");

  // 3. Next poll returns genuinely new server state (e.g. another client advanced seen_id / cleared).
  const newerServer = { hidden: false, unread: false, seen_id: "20", manual_unread_revision: null };
  void queryClient.invalidateQueries({ queryKey: ["live-chat", "roster"] });
  await waitFor(() => expect(harness.rosterQueue).toHaveLength(3));
  await act(async () => {
    harness.rosterQueue[2].resolve([makeAgent(newerServer)]);
    await Promise.resolve();
  });

  await waitFor(() => expect(view.getAttribute("data-seen-id")).toBe("20"));
  expect(view.getAttribute("data-unread")).toBe("false");
});

it("keeps continuation available and omits readDocument/readActivity unless capabilities are granted", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_id: "5", manual_unread_revision: null };
  const withoutCaps = setupLiveHarness(initial);
  const view = renderWithProviders(
    <LiveChat client={withoutCaps.client} getJournal={() => null}>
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
    <LiveChat client={withCaps.client} getJournal={() => null}>
      <withCaps.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("can-read-document").textContent).toBe("true");
  expect(screen.getByTestId("can-read-activity").textContent).toBe("true");
});

it("preserves external agent running status even when continuation hasActiveWork is false", async () => {
  useStore.getState().setActiveId(AGENT_ID);
  const initial = { hidden: false, unread: false, seen_id: "11", manual_unread_revision: null };
  const extHarness = setupLiveHarness(initial, { kind: "external", status: "running" });
  const extView = renderWithProviders(
    <LiveChat client={extHarness.client} getJournal={() => null}>
      <extHarness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("agent-view").getAttribute("data-status")).toBe("running");
  extView.unmount();

  const clusterHarness = setupLiveHarness(initial, { kind: "cluster", status: "running" });
  renderWithProviders(
    <LiveChat client={clusterHarness.client} getJournal={() => null}>
      <clusterHarness.Surface />
    </LiveChat>,
    { wallNow: Date.now },
  );

  await waitFor(() => expect(screen.getByTestId("has-continuation").textContent).toBe("true"));
  expect(screen.getByTestId("agent-view").getAttribute("data-status")).toBe("idling");
});
