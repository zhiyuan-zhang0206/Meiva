import { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import type { ComponentType } from "react";
import { expect, it, vi } from "vitest";

import { Composer } from "@/components/conversation/composer";
import { QuestionPanel } from "@/components/conversation/pending-questions";
import { PendingStrip } from "@/components/conversation/pending-strip";
import { AgentStepsCard } from "@/components/conversation/steps/agent-steps";
import { TimelineView } from "@/components/timeline";
import { formatAbsolute } from "@/lib/format/time";
import { createLiveChatClient, INBOX_REJECTED_BEFORE_ADMISSION, type LiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import { ApiError } from "@/lib/transport/api";
import type { LiveChatAgent, LiveCliTurn, LiveInboxTurn, LiveTimelinePage, LiveTurn } from "@/lib/transport/host/live-wire";
import { renderWithProviders } from "@/test-support/render";

import { useLiveReadState } from "./read-state";
import { useLiveConversation } from "./view";

const agent: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001",
  alias: "228",
  node: "mini",
  harness: "claude_code",
  capabilities: { submit: true, stop: true },
};

function inbox(id: number): Pick<LiveInboxTurn, "timeline_key" | "timeline_seq" | "inbox_id" | "inbox_id_decimal"> {
  return { timeline_key: `inbox:${id}`, timeline_seq: String(id), inbox_id: id, inbox_id_decimal: String(id) };
}

const initial: LiveInboxTurn = {
  ...inbox(1),
  input: "A current message",
  input_source: "user",
  status: "completed",
  reply: "The complete answer",
  cancel_requested: false,
};

function ConversationStatus({ client, row = agent }: { client: LiveChatClient; row?: LiveChatAgent }) {
  const turn = useLiveConversation(row, client, { storage: window.sessionStorage, subtle: crypto.subtle });
  return (
    <>
      {turn.items.map(({ item_id, hostSendNotSubmitted, payload }) => (
        <div key={item_id} data-testid="conversation-item" data-not-submitted={hostSendNotSubmitted}>{payload}</div>
      ))}
      <PendingStrip items={turn.pendingMessages} />
      <div data-testid="turn-notice">{turn.status}</div>
      <button type="button" disabled={!turn.canStop} onClick={turn.stop}>Stop test turn</button>
      <button type="button" disabled={!turn.canSend}>Send test message</button>
      {turn.hasMoreOlder && <button type="button" onClick={() => turn.loadOlder(true)}>Load earlier test messages</button>}
    </>
  );
}

function renderTurn(
  entry: LiveTurn,
  { cancel, timeline, subscribe, row = agent, Surface = ConversationStatus }: {
    row?: LiveChatAgent;
    cancel?: () => Promise<unknown>;
    timeline?: (path: string) => Promise<unknown>;
    subscribe?: (emit: (frame: LiveChatFrame) => void) => void;
    Surface?: ComponentType<{ client: LiveChatClient }>;
  } = {},
) {
  const scope = { roster: null, liveAgents: new Map([[row.agent, row]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      if (path.endsWith("/cancel") && cancel) return cancel();
      if (path.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      return timeline ? timeline(path) : Promise.resolve({
        entries: [entry], next_cursor: null,
        ...("status" in entry && entry.status === "running" ? { active_turn_id: "live-turn" } : {}),
      });
    },
    (_path, signal, emit) => new Promise<void>((resolve) => {
      subscribe?.(emit);
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  return renderWithProviders(<Surface client={client} />, { wallNow: Date.now });
}

it("shows the answer without a separate success status", async () => {
  renderTurn(initial);
  expect(await screen.findByText("The complete answer")).toBeTruthy();
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
});

it.each([
  { history: false, failedRefreshes: 0 },
  { history: true, failedRefreshes: 1 },
  { history: true, failedRefreshes: 4 },
])("updates attached Working after $failedRefreshes failed head refreshes", async ({ history, failedRefreshes }) => {
  const row: LiveChatAgent = { ...agent, harness: "antigravity", capabilities: { submit: true, stop: false } };
  function AttachedTimeline({ client }: { client: LiveChatClient }) {
    const turn = useLiveConversation(row, client, null);
    return <TimelineView items={turn.items} turnActive={turn.hasActiveWork} attachedRunning={turn.attachedRunning} />;
  }
  const acknowledged: LiveTurn = { ...initial, reply: null };
  const work: LiveTurn = {
    ...initial, ...inbox(2), timeline_key: "native:binding:opening", input: "", reply: null,
    entry_kind: "display_to_user",
    native_items: [{ item_id: "call", kind: "agent_code", payload: "Settled tool", show_timestamp: false, user_facing: false }],
  };
  let status: LiveTimelinePage["attached_run_status"] = "running";
  let publish: ((frame: LiveChatFrame) => void) | undefined;
  let refreshAttempts = 0;
  renderTurn(acknowledged, {
    Surface: AttachedTimeline,
    row,
    subscribe: (emit) => { publish = emit; },
    timeline: () => {
      if (status === "idle" && refreshAttempts++ < failedRefreshes) {
        return Promise.reject(new ApiError(503, "Temporary timeline failure"));
      }
      return Promise.resolve({
        entries: history ? [work, acknowledged] : [acknowledged],
        next_cursor: null,
        attached_run_status: status,
      });
    },
  });
  expect(await screen.findAllByText("Working", { exact: true })).toHaveLength(1);
  if (history) expect(screen.getByText("Worked", { exact: true })).toBeTruthy();

  status = "idle";
  act(() => publish?.({ kind: "timeline_head" }));
  await waitFor(() => expect(screen.queryByText("Working", { exact: true })).toBeNull(), { timeout: 3_000 });
  expect(refreshAttempts).toBe(Math.min(failedRefreshes + 1, 4));
  if (history) expect(screen.getByText("Worked", { exact: true })).toBeTruthy();
});

it("shows both Host message times in the original hover and touch footers", async () => {
  const inputTime = "2026-12-14T03:10:01+00:00";
  const replyTime = "2026-12-14T03:11:02+00:00";
  function ConversationTimeline({ client }: { client: LiveChatClient }) {
    const turn = useLiveConversation(agent, client, null);
    return <TimelineView items={turn.items} />;
  }
  renderTurn({ ...initial, input_created_at: inputTime, reply_created_at: replyTime }, {
    Surface: ConversationTimeline,
  });
  await screen.findByText(initial.input);
  for (const [time, body, role] of [
    [inputTime, "user-message-bubble", "user"],
    [replyTime, "agent-message-prose", "assistant"],
  ] as const) {
    const stamp = screen.getByTitle(formatAbsolute(time));
    expect(stamp.closest("[data-message-role]")?.getAttribute("data-message-role")).toBe(role);
    const footer = stamp.closest('[data-testid="card-chrome"]');
    expect(footer?.classList.contains("group-hover/msgcard:opacity-100")).toBe(true);
    expect(footer?.classList.contains("opacity-0")).toBe(true);
    fireEvent.pointerDown(screen.getByTestId(body), { pointerType: "touch" });
    expect(footer?.classList.contains("opacity-100")).toBe(true);
  }
});

it("keeps counting Host work across SSE updates and freezes the proven duration", async () => {
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  const startedAt = "2026-12-14T03:10:00Z";
  const clockSkewMs = 20_000;
  vi.setSystemTime(Date.parse(startedAt) + clockSkewMs);
  let entry: LiveInboxTurn = { ...initial, status: "running", reply: null, started_at: startedAt };
  let publish: ((frame: LiveChatFrame) => void) | undefined;
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => Promise.resolve(path.endsWith("/questions")
      ? { open: [] }
      : path.endsWith("/steps")
        ? { goal: null, steps: [], updated_at: null, max_visible_items: 6 }
        : {
          entries: [entry], next_cursor: null, server_now: new Date(Date.now() - clockSkewMs).toISOString(),
        }),
    (_path, signal, emit) => new Promise<void>((resolve) => {
      publish = emit;
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  function ConversationTimeline() {
    const turn = useLiveConversation(agent, client, null);
    return <TimelineView items={turn.items} turnActive={turn.hasActiveWork}
      activeTurnStartedAt={turn.activeTurnStartedAt} serverClockOffsetMs={turn.serverClockOffsetMs} />;
  }

  const { unmount } = renderWithProviders(<ConversationTimeline />, { wallNow: () => Date.now() });
  try {
    await screen.findByText("Working for 1s");
    expect(screen.getByTestId("pending-live-activity-window")).toBeTruthy();
    act(() => { vi.advanceTimersByTime(2_000); });
    expect(screen.getByText("Working for 2s")).toBeTruthy();

    for (const item of [
      { item_id: "reasoning", kind: "agent_reasoning", payload: "Compare options" },
      { item_id: "code", kind: "agent_code", payload: "Inspect fixture" },
      { item_id: "note", kind: "agent_chat", payload: "Internal note", user_facing: false },
    ] satisfies NonNullable<LiveInboxTurn["work_items"]>) {
      entry = { ...entry, work_items: [...(entry.work_items ?? []), item] };
      act(() => publish?.({ kind: "timeline_head" }));
      await waitFor(() => expect(screen.getByTestId("turn-toggle")).toBeTruthy());
      await waitFor(() => expect(screen.getByTestId("turn-toggle").closest("[data-turn-id]")
        ?.getAttribute("data-turn-member-ids")).toContain(item.item_id));
      expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 2s");
    }
    act(() => { vi.advanceTimersByTime(1_000); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 3s");

    entry = { ...entry, status: "completed", reply: initial.reply, ended_at: "2026-12-14T03:10:04Z" };
    act(() => publish?.({ kind: "timeline_head" }));
    await screen.findByText("Worked for 4s");
    act(() => { vi.advanceTimersByTime(2_000); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 4s");

    entry = { ...entry, ended_at: null };
    act(() => publish?.({ kind: "timeline_head" }));
    await screen.findByText("Worked", { exact: true });

    entry = { ...entry, status: "running", reply: null, started_at: null };
    act(() => publish?.({ kind: "timeline_head" }));
    await screen.findByText("Working", { exact: true });
    act(() => { vi.advanceTimersByTime(2_000); });
    expect(screen.getByTestId("turn-toggle").textContent).toBe("Working");
  } finally {
    unmount();
    vi.useRealTimers();
  }
});

it.each([
  ["received", false, false],
  ["running", false, true],
  ["running", true, false],
] as const)("keeps the composer clear for a %s turn with cancel requested %s", async (status, cancel_requested, canStop) => {
  renderTurn({ ...initial, status, cancel_requested, reply: null });
  await screen.findByText(initial.input);
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
  expect(screen.getByRole("button", { name: "Stop test turn" }).hasAttribute("disabled")).toBe(!canStop);
  expect(screen.getByRole("button", { name: "Send test message" }).hasAttribute("disabled")).toBe(false);
});

it.each([
  { status: "failed", failure_reason: "interrupted" },
  { status: "failed", failure_reason: "not_submitted", input_source: "other" },
] as const)("keeps the message and composer without showing $failure_reason", async (terminal) => {
  renderTurn({ ...initial, ...terminal, reply: null });
  expect((await screen.findByText(initial.input)).getAttribute("data-not-submitted")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
  expect(screen.getByRole("button", { name: "Send test message" }).hasAttribute("disabled")).toBe(false);
});

it("flags the user message that did not reach the harness and keeps sending available", async () => {
  renderTurn({ ...initial, status: "failed", failure_reason: "not_submitted", reply: null });
  expect((await screen.findByText(initial.input)).getAttribute("data-not-submitted")).toBe("true");
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
  expect(screen.getByRole("button", { name: "Send test message" }).hasAttribute("disabled")).toBe(false);
});

it("reports a rejected timeline read and leaves sending unavailable", async () => {
  renderTurn(initial, { timeline: () => Promise.reject(new ApiError(404, "Conversation not found")) });
  expect((await screen.findByRole("alert")).textContent).toBe("The conversation is unavailable.");
  expect(screen.getByRole("button", { name: "Send test message" }).hasAttribute("disabled")).toBe(true);
});

it("does not render needs-reconciliation alerts for a reconciliation_required turn", async () => {
  renderTurn({ ...initial, status: "reconciliation_required", reply: null });
  await screen.findByText(initial.input);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(/needs reconciliation/i)).toBeNull();
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
});

it("shows the selected Agent's cached timeline immediately while the network is pending", async () => {
  const nextAgent: LiveChatAgent = { ...agent, agent: "0190a000-0000-7000-8000-000000000002", alias: "229" };
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent], [nextAgent.agent, nextAgent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => path.endsWith("/questions")
      ? Promise.resolve({ open: [] })
      : path.endsWith("/steps")
        ? Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 })
        : new Promise(() => undefined),
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  const { queryClient, rerender } = renderWithProviders(<ConversationStatus client={client} />, { wallNow: Date.now });
  for (const row of [agent, nextAgent]) {
    queryClient.setQueryData(["original-chat", "live-timeline", row.agent, row.node, row.alias], {
      pages: [{ entries: [{ ...initial, reply: `Cached Agent ${row.alias}` }], next_cursor: null }],
      pageParams: [0],
    });
  }
  await screen.findByText("Cached an agent");
  rerender(<ConversationStatus client={client} row={nextAgent} />);
  expect(screen.getByText("Cached an agent")).toBeTruthy();
  expect(screen.queryByText("Cached an agent")).toBeNull();
  rerender(<ConversationStatus client={client} />);
  expect(screen.getByText("Cached an agent")).toBeTruthy();
});

it("does not render needs-reconciliation alerts after stopping a turn", async () => {
  renderTurn({ ...initial, status: "reconciliation_required", cancel_requested: true, reply: null });
  await screen.findByText(initial.input);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(/needs reconciliation/i)).toBeNull();
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
});

it("submits a stop once and keeps the composer clear after confirmation", async () => {
  let stops = 0;
  const { queryClient } = renderTurn({ ...initial, status: "running", reply: null }, { cancel: () => {
    stops += 1;
    return Promise.resolve({ agent: agent.agent, turn_id: "live-turn", cancel_requested: true });
  } });
  await screen.findByText(initial.input);
  const stop = screen.getByRole("button", { name: "Stop test turn" });
  fireEvent.click(stop);
  await waitFor(() => expect(stops).toBe(1));
  await waitFor(() => expect(queryClient.isMutating()).toBe(0));
  expect(stop.hasAttribute("disabled")).toBe(true);
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
});

it("can stop a harness-owned turn without an inbox member", async () => {
  const cancel = vi.fn(() => Promise.resolve({
    agent: agent.agent, turn_id: "background-turn", cancel_requested: true,
  }));
  renderTurn(initial, {
    timeline: () => Promise.resolve({ entries: [], next_cursor: null, active_turn_id: "background-turn" }),
    cancel,
  });
  const button = screen.getByRole("button", { name: "Stop test turn" });
  await waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
  fireEvent.click(button);
  await waitFor(() => expect(cancel).toHaveBeenCalledOnce());
});

it("reports an unconfirmed stop and keeps retry available", async () => {
  renderTurn({ ...initial, status: "running", reply: null }, {
    cancel: () => Promise.reject(new Error("cancel failed")),
  });
  await screen.findByText(initial.input);
  const stop = screen.getByRole("button", { name: "Stop test turn" });
  fireEvent.click(stop);
  expect((await screen.findByRole("alert")).textContent).toBe("The stop request could not be confirmed. You can retry it.");
  expect(stop.hasAttribute("disabled")).toBe(false);
});

it("keeps the unavailable-reply notice after the turn completes", async () => {
  renderTurn({ ...initial, reply: null, reply_unavailable: true });
  expect(await screen.findByText("Provider evidence for this reply is currently unavailable.")).toBeTruthy();
  expect(screen.queryByRole("status")).toBeNull();
});


it("uses a separate opaque cursor after the oldest live page and keeps earlier pages through live refresh", async () => {
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const queries: URLSearchParams[] = [];
  const stream: { emit?: (frame: LiveChatFrame) => void } = {};
  let questionReads = 0;
  let latestInput = "Latest live question";
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      const url = new URL(path, "https://fixture.test");
      if (url.pathname.endsWith("/questions")) {
        questionReads += 1;
        return Promise.resolve({ open: [] });
      }
      if (url.pathname.endsWith("/steps")) {
        return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      }
      const query = url.searchParams;
      queries.push(query);
      const prior = query.get("before_prior_id");
      if (prior === "older:1") return Promise.resolve({
        entries: [], next_cursor: null, next_before_prior_id: null, prior_messages: [
          { id: "a".repeat(64), role: "user", content: "Oldest fixture message", created_at: "2026-01-15T08:00:00Z" },
        ],
      });
      const before = query.get("before");
      if (before === "seq1:2") return Promise.resolve({
        entries: [initial], next_cursor: null, next_before_prior_id: "older:1", prior_messages: [
          { id: "b".repeat(64), role: "assistant", content: "Newest old fixture message", created_at: "2026-01-15T08:00:01Z" },
        ],
      });
      return Promise.resolve({ entries: [{ ...initial, ...inbox(2), input: latestInput }], next_cursor: "seq1:2" });
    },
    (_path, signal, emit) => new Promise<void>((resolve) => {
      stream.emit = emit;
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  renderWithProviders(<ConversationStatus client={client} />, { wallNow: Date.now });
  await screen.findByText("Latest live question");
  expect(screen.queryByText("Newest old fixture message")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Load earlier test messages" }));
  await screen.findByText("Newest old fixture message");
  expect(screen.queryByText("Oldest fixture message")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Load earlier test messages" }));
  await screen.findByText("Oldest fixture message");
  expect(screen.getAllByTestId("conversation-item").slice(0, 3).map((row) => row.textContent))
    .toEqual(["Oldest fixture message", "Newest old fixture message", "A current message"]);
  expect(queries.map((query) => [query.get("before"), query.get("before_prior_id")])).toEqual([
    [null, "latest"], ["seq1:2", "latest"], [null, "older:1"],
  ]);

  latestInput = "Refreshed latest question";
  const emit = stream.emit;
  if (!emit) throw new Error("Missing test stream.");
  act(() => emit({ kind: "timeline_head" }));
  await screen.findByText(latestInput);
  expect(screen.getAllByText("Oldest fixture message")).toHaveLength(1);
  expect(queries.slice(3).map((query) => [query.get("before"), query.get("before_prior_id")]))
    .toEqual([[null, "latest"]]);
  expect(questionReads).toBe(1);
});

it("retains reply text across work updates and drops it on settle, reset or Agent switch", async () => {
  const nextAgent: LiveChatAgent = { ...agent, agent: "0190a000-0000-7000-8000-000000000002", alias: "229" };
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent], [nextAgent.agent, nextAgent]]) };
  let entry: LiveInboxTurn = { ...initial, status: "running", reply: null };
  const listeners = new Map<string, (frame: LiveChatFrame) => void>();
  const client = createLiveChatClient(
    () => scope,
    (path) => Promise.resolve(path.endsWith("/questions")
      ? { open: [] }
      : path.endsWith("/steps")
        ? { goal: null, steps: [], updated_at: null, max_visible_items: 6 }
        : { entries: path.includes(agent.agent) ? [entry] : [], next_cursor: null }),
    (path, signal, emit) => new Promise<void>((resolve) => {
      const key = path.includes(agent.agent) ? agent.agent : nextAgent.agent;
      listeners.set(key, emit);
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  const { rerender } = renderWithProviders(<ConversationStatus client={client} />, { wallNow: Date.now });
  await screen.findByText(initial.input);
  const emit = listeners.get(agent.agent);
  if (!emit) throw new Error("Missing test stream.");
  const draft = { kind: "runtime_draft", inbox_id: "1", block: 0, index: 0, text: "One " } as const;
  act(() => emit(draft));
  expect(screen.getByText("One")).toBeTruthy();

  entry = { ...entry, work_items: [{ item_id: "read", kind: "agent_code", payload: "Read file" }] };
  act(() => emit({ kind: "timeline_head" }));
  await screen.findByText("Read file");
  expect(screen.getByText("One")).toBeTruthy();
  act(() => emit({ ...draft, index: 1, text: "two" }));
  expect(screen.getByText("One two")).toBeTruthy();

  const progress = { item_id: "progress", kind: "agent_chat", payload: "One two", user_facing: true } as const;
  entry = { ...entry, work_items: [...(entry.work_items ?? []), progress] };
  act(() => emit({ kind: "timeline_head" }));
  await waitFor(() => expect(screen.getAllByText("One two")).toHaveLength(1));

  act(() => emit({ kind: "reset" }));
  await waitFor(() => expect(screen.getAllByText("One two")).toHaveLength(1));
  act(() => emit({ ...draft, text: "Before settle" }));
  expect(screen.getByText("Before settle")).toBeTruthy();
  entry = { ...initial, work_items: [progress, { item_id: "read", kind: "agent_code", payload: "Read file" }] };
  act(() => emit({ kind: "timeline_head" }));
  await screen.findByText("The complete answer");
  expect(screen.queryByText("Before settle")).toBeNull();
  expect(screen.queryByText("One two")).toBeNull();

  entry = { ...entry, status: "running", reply: null };
  act(() => emit({ kind: "timeline_head" }));
  await waitFor(() => expect(screen.queryByText("The complete answer")).toBeNull());
  act(() => emit({ ...draft, text: "Before switch" }));
  expect(screen.getByText("Before switch")).toBeTruthy();
  rerender(<ConversationStatus client={client} row={nextAgent} />);
  expect(screen.queryByText("Before switch")).toBeNull();
  act(() => emit({ ...draft, text: "Late from old host" }));
  expect(screen.queryByText("Late from old host")).toBeNull();
  rerender(<ConversationStatus client={client} />);
  await screen.findByText(initial.input);
  expect(screen.queryByText("Before switch")).toBeNull();
});

const queuedText = "A second user message";
const quote = {
  source_agent_id: agent.agent,
  source_item_id: "host-message",
  source_role: "assistant",
  author: "Agent",
  text: "Quoted earlier answer",
  created_at: null,
} as const;
const imageId = "0190a000-0000-4a2f-8180-4641140eeb2e";
const fileId = "0190a000-0000-4840-8b4d-71db5a30c58f";
const stageQueue = { seq: 1, files: [new File(["x"], "draft.txt", { type: "text/plain" })] };

function renderPendingConversation({ upload = false } = {}) {
  const row: LiveChatAgent = { ...agent, capabilities: { ...agent.capabilities, attachments: true } };
  const files = [
    { id: fileId, name: "notes.txt", size: 1, content_type: "text/plain" },
    { id: imageId, name: "preview.png", size: 1, content_type: "image/png" },
  ];
  const running = { ...initial, status: "running", reply: null } as const;
  const queued: LiveTurn = {
    ...running, ...inbox(2), status: "received", input: queuedText,
    quote: { source_item_id: quote.source_item_id, role: quote.source_role, text: quote.text },
    attachments: files,
  };
  let entries: LiveInboxTurn[] = [running];
  let emitFrame: ((event: LiveChatFrame) => void) | undefined;
  const attachmentReads: string[] = [];
  const requests: unknown[] = [];
  const submissions: ReturnType<typeof Promise.withResolvers<unknown>>[] = [];
  const scope = { roster: null, liveAgents: new Map([[row.agent, row]]) };
  const client = createLiveChatClient(
    () => scope,
    async (path, _signal, body) => {
      if (path.endsWith("/inbox")) {
        requests.push(body);
        const submission = Promise.withResolvers<unknown>();
        submissions.push(submission);
        return await submission.promise;
      }
      if (path.endsWith("/questions")) return { open: [] };
      if (path.endsWith("/steps")) return { goal: null, steps: [], updated_at: null, max_visible_items: 6 };
      if (path.includes("/attachments/")) {
        attachmentReads.push(path);
        return { id: imageId, name: "preview.png", size: 1, content_type: "image/png", data: "AA==", next_offset: null };
      }
      return { entries, next_cursor: null };
    },
    async (_path, signal, emit) => {
      emitFrame = emit;
      await new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
    },
  );
  const readAttachment = (id: string, signal: AbortSignal) => client.readAttachment(row, id, signal);
  const hostUploads = {
    stage: (file: File) => Promise.resolve({ file_id: fileId, name: file.name, size: file.size, content_type: file.type }),
    discard: vi.fn(() => Promise.resolve()),
  };
  function Surface() {
    const turn = useLiveConversation(row, client, { storage: window.sessionStorage, subtle: crypto.subtle });
    return <>
      <section aria-label="Timeline">
        <TimelineView items={turn.items} turnActive={turn.hasActiveWork} activeTurnStartedAt={turn.activeTurnStartedAt} />
      </section>
      <div data-testid="composer-bottom-dock">
        <PendingStrip items={turn.pendingMessages} host={{ ...row, readAttachment }} />
        <Composer
          diagnostics={{ warn: vi.fn(), error: vi.fn() }}
          mode={turn.hasActiveWork ? "busy" : "idle"}
          quoteSelection={{ quote, revision: 1 }}
          quoteAddress={row.agent}
          onSend={turn.submit}
          onStop={() => turn.stop()}
          canSend={turn.canSend}
          hostUploads={upload ? hostUploads : undefined}
          stageQueue={upload ? stageQueue : undefined}
        />
      </div>
    </>;
  }
  return {
    ...renderWithProviders(<Surface />, { wallNow: () => Date.now() }), attachmentReads, requests, submissions, hostUploads, files,
    publish: (state: "received" | "running", operationKey?: string) => {
      const message = operationKey ? {
        ...queued, browser_send_id: operationKey.replace(/^node-send-v2:/, "web-send:"),
      } : queued;
      entries = state === "received" ? [message, running] : [
        { ...message, status: "running" }, { ...running, status: "completed", reply: initial.reply },
      ];
      if (!emitFrame) throw new Error("Missing live stream");
      emitFrame({ kind: "timeline_head" });
    },
  };
}

it("spins the Send button until receipt and moves the pending card into the timeline on claim", async () => {
  window.sessionStorage.clear();
  const { attachmentReads, publish, requests, submissions, files } = renderPendingConversation();
  const timeline = within(screen.getByRole("region", { name: "Timeline" }));
  const first = await timeline.findByText(initial.input);
  const working = await timeline.findByText(/^Working/);
  expect(first.compareDocumentPosition(working) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  const composer = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message your agent" });
  fireEvent.change(composer, { target: { value: queuedText } });
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  const sending = screen.getByRole("button", { name: "Sending" });
  expect(sending.querySelector(".animate-spin")).toBeTruthy();
  expect(screen.queryByTestId("pending-strip")).toBeNull();
  expect(composer.value).toBe(queuedText);
  expect(composer.disabled || composer.readOnly).toBe(false);
  await waitFor(() => expect(submissions).toHaveLength(1));
  const request = requests[0] as { operation_key: string };
  act(() => submissions[0].resolve({
    ...request, agent: agent.agent, digest: "fixture", inbox_operation_id: "fixture", inbox_id: 2, inserted: true,
    attachment_payload: JSON.stringify({ attachments: files }),
  }));
  const dock = within(screen.getByTestId("composer-bottom-dock"));
  expect(await dock.findByText("1 pending")).toBeTruthy();
  expect(composer.value).toBe("");
  expect(dock.queryByRole("button", { name: "Sending" })).toBeNull();
  expect(within(dock.getByTestId("pending-strip")).getByTestId("pending-quote").textContent).toContain(quote.text);
  expect(dock.getAllByText(queuedText)).toHaveLength(1);
  expect(timeline.queryByText(queuedText)).toBeNull();

  const preview = await dock.findByRole("img", { name: "pending image" });
  expect(preview.getAttribute("src")).toMatch(/^blob:/);
  expect(preview.classList.contains("h-10")).toBe(true);
  expect(preview.classList.contains("w-10")).toBe(true);
  expect(attachmentReads).toEqual([expect.stringContaining(`/attachments/${imageId}?`)]);
  expect(dock.getAllByTestId("pending-file-chip").map((chip) => chip.textContent)).toEqual([
    expect.stringContaining("notes.txt"), expect.stringContaining("preview.png"),
  ]);
  expect(within(dock.getByTestId("pending-strip")).getByTestId("pending-quote").textContent).toContain(quote.text);
  expect(timeline.getByText(/^Working/)).toBe(working);

  await act(() => {
    publish("received", request.operation_key);
    return Promise.resolve();
  });
  expect(dock.getAllByText(queuedText)).toHaveLength(1);
  act(() => publish("running", request.operation_key));
  expect(await timeline.findByText(queuedText)).toBeTruthy();
  expect(screen.queryByTestId("pending-strip")).toBeNull();
  expect(screen.getAllByText(queuedText)).toHaveLength(1);
});

it.each([503, 422])("preserves the editable quoted draft, files and send key after HTTP %s", async (status) => {
  window.sessionStorage.clear();
  const { requests, submissions } = renderPendingConversation({ upload: true });
  await screen.findByText(initial.input);
  const composer = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message your agent" });
  fireEvent.change(composer, { target: { value: queuedText } });
  const send = () => fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "Send message" }).disabled).toBe(false));
  send();
  expect(screen.getByRole("button", { name: "Sending" })).toBeTruthy();
  expect(screen.queryByTestId("pending-strip")).toBeNull();
  await waitFor(() => expect(submissions).toHaveLength(1));
  act(() => submissions[0].reject(new ApiError(status, "Rejected", status === 422 ? { code: INBOX_REJECTED_BEFORE_ADMISSION } : undefined)));
  await screen.findByRole("button", { name: "Send message" });
  expect(screen.queryByTestId("pending-strip")).toBeNull();
  expect(composer.value).toBe(queuedText);
  expect(composer.disabled || composer.readOnly).toBe(false);
  expect(screen.getByText(quote.text)).toBeTruthy();
  expect(screen.getByText("draft.txt")).toBeTruthy();
  send();
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(requests[0]).toMatchObject({ attachment_ids: [fileId], quote: { text: quote.text } });
  expect(requests[1]).toEqual(requests[0]);
  act(() => submissions[1].reject(new ApiError(503, "Unavailable")));
  await screen.findByRole("button", { name: "Send message" });
  expect(screen.queryByTestId("pending-strip")).toBeNull();
  window.sessionStorage.clear();
});

it("discards staged files on leaving their Host composer", async () => {
  window.sessionStorage.clear();
  const { hostUploads, unmount } = renderPendingConversation({ upload: true });
  await screen.findByText("draft.txt");
  await waitFor(() => expect(screen.getByRole("button", { name: /Remove draft.txt/i })).toBeTruthy());
  unmount();
  expect(hostUploads.discard).toHaveBeenCalledExactlyOnceWith(fileId);
});

it("waits for the receipt when a timeline read sees the queued row first and preserves edits made during the POST", async () => {
  window.sessionStorage.clear();
  const { publish, requests, submissions, queryClient } = renderPendingConversation();
  await screen.findByText(initial.input);
  const composer = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message your agent" });
  fireEvent.change(composer, { target: { value: queuedText } });
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  await waitFor(() => expect(submissions).toHaveLength(1));
  const request = requests[0] as { operation_key: string };
  await act(() => {
    publish("received", request.operation_key);
    return Promise.resolve();
  });
  const [timeline] = queryClient.getQueriesData<{ pages: LiveTimelinePage[] }>({
    queryKey: ["original-chat", "live-timeline", agent.agent],
  });
  expect(timeline[1]?.pages[0]?.entries[0]).toMatchObject({ status: "received" });
  expect(screen.getByRole("button", { name: "Sending" })).toBeTruthy();
  expect(screen.queryByTestId("pending-strip")).toBeNull();
  fireEvent.change(composer, { target: { value: "Next draft" } });
  act(() => submissions[0].resolve({ ...request, agent: agent.agent, digest: "fixture", inbox_operation_id: "fixture", inbox_id: 2, inserted: true }));
  expect(await screen.findByText("1 pending")).toBeTruthy();
  expect(composer.value).toBe("Next draft");
  expect(screen.queryByRole("button", { name: "Sending" })).toBeNull();
  expect(screen.getAllByText(queuedText)).toHaveLength(1);
});

it("reads through a queue-filled head page to the active turn", async () => {
  const queued = { ...initial, status: "received", reply: null } as const;
  renderTurn(initial, { timeline: (path) => Promise.resolve(path.includes("before=seq1%3A2") ? {
    entries: [{ ...initial, status: "running", reply: null }], next_cursor: null,
  } : {
    entries: [{ ...queued, ...inbox(2), input: queuedText }], next_cursor: "seq1:2", active_turn_id: "live-turn",
  }) });
  expect(await screen.findByText("1 pending")).toBeTruthy();
  expect(screen.getByTestId("conversation-item").textContent).toBe(initial.input);
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Stop test turn" }).disabled).toBe(false);
});

it("reads through a CLI-only managed head page to the active inbox row", async () => {
  const cli: LiveCliTurn = {
    timeline_key: "cli:2:3",
    timeline_seq: "3",
    entry_kind: "cli_turn",
    publication_id: 3,
    publication_id_decimal: "3",
    result: {},
    reply: "Background task done.",
    reply_created_at: "2026-12-14T03:10:02+00:00",
  };
  const active: LiveInboxTurn = {
    ...initial,
    ...inbox(2),
    input: "Active inbox request",
    status: "running",
    reply: null,
    cancel_requested: false,
    work_items: [],
  };
  const queries: (string | null)[] = [];
  renderTurn(active, {
    timeline: (path) => {
      const before = new URL(path, "https://fixture.test").searchParams.get("before");
      queries.push(before);
      if (before === "seq1:3") {
        return Promise.resolve({
          entries: [active],
          next_cursor: null,
        } satisfies LiveTimelinePage);
      }
      return Promise.resolve({
        entries: [cli],
        next_cursor: "seq1:3",
        active_turn_id: "live-turn",
      } satisfies LiveTimelinePage);
    },
  });
  expect(await screen.findByText(active.input)).toBeTruthy();
  expect(queries).toEqual([null, "seq1:3"]);
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Stop test turn" }).disabled).toBe(false);
});

it("fetches fresh /timeline pages on consecutive timeline_head wakeups even with 5-minute default staleTime", async () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { staleTime: 5 * 60_000, retry: false } },
  });
  let entry: LiveInboxTurn = { ...initial, status: "running", reply: null, work_items: [] };
  let timelineFetches = 0;
  let publish: ((frame: LiveChatFrame) => void) | undefined;
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      if (path.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      timelineFetches += 1;
      return Promise.resolve({ entries: [entry], next_cursor: null });
    },
    (_path, signal, emit) => new Promise<void>((resolve) => {
      publish = emit;
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  renderWithProviders(<ConversationStatus client={client} />, { queryClient, wallNow: Date.now });
  await screen.findByText(initial.input);
  expect(timelineFetches).toBe(1);

  entry = {
    ...entry,
    work_items: [{ item_id: "step-1", kind: "agent_reasoning", payload: "First live thought" }],
  };
  act(() => publish?.({ kind: "timeline_head" }));
  await screen.findByText("First live thought");
  expect(timelineFetches).toBe(2);

  entry = {
    ...entry,
    work_items: [
      ...(entry.work_items ?? []),
      { item_id: "step-2", kind: "agent_code", payload: "Read config" },
    ],
  };
  act(() => publish?.({ kind: "timeline_head" }));
  await screen.findByText("Read config");
  expect(timelineFetches).toBe(3);

  entry = { ...entry, status: "completed", reply: "All live work finished" };
  act(() => publish?.({ kind: "timeline_head" }));
  await screen.findByText("All live work finished");
  expect(timelineFetches).toBe(4);
});

it("renders at most one active Working block across steered user and agent messages and preserves completed work blocks", async () => {
  let entries: LiveInboxTurn[] = [
    {
      ...inbox(75),
      inbox_id_decimal: "75",
      status: "running",
      input: "First user request",
      input_source: "user",
      input_created_at: "2026-12-15T00:00:00Z",
      started_at: "2026-12-15T00:00:00Z",
      reply: null,
      cancel_requested: false,
      work_items: [
        {
          item_id: "w1",
          kind: "agent_code",
          payload: "Inspect root",
          started_at: "2026-12-15T00:00:01Z",
          ended_at: "2026-12-15T00:00:02Z",
        },
        {
          item_id: "w2",
          kind: "agent_code",
          payload: "Handle steered follow-up",
          started_at: "2026-12-15T00:00:05Z",
          ended_at: "2026-12-15T00:00:06Z",
        },
      ],
    },
    {
      ...inbox(76),
      inbox_id_decimal: "76",
      foreground_inbox_id: 75,
      status: "running",
      input: "Mid-turn user steer",
      input_source: "user",
      input_created_at: "2026-12-15T00:00:03Z",
      started_at: "2026-12-15T00:00:03Z",
      reply: null,
      cancel_requested: false,
    },
    {
      ...inbox(77),
      inbox_id_decimal: "77",
      foreground_inbox_id: 75,
      status: "running",
      input: "Peer subagent update",
      input_source: "other",
      input_origin: "agent:0190a000-0000-7000-8000-000000000099",
      input_sender_alias: "99",
      input_created_at: "2026-12-15T00:00:04Z",
      started_at: "2026-12-15T00:00:04Z",
      reply: null,
      cancel_requested: false,
    },
    {
      ...inbox(78),
      inbox_id_decimal: "78",
      foreground_inbox_id: 75,
      status: "running",
      input: "Latest user steer",
      input_source: "user",
      input_created_at: "2026-12-15T00:00:08Z",
      started_at: "2026-12-15T00:00:08Z",
      reply: null,
      cancel_requested: false,
    },
  ];
  let publish: ((frame: LiveChatFrame) => void) | undefined;
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => Promise.resolve(path.endsWith("/questions")
      ? { open: [] }
      : path.endsWith("/steps")
        ? { goal: null, steps: [], updated_at: null, max_visible_items: 6 }
        : {
          entries: entries.toReversed(), next_cursor: null, server_now: "2026-12-15T00:00:10Z",
          ...(entries.some((entry) => entry.status === "running") ? { active_turn_id: "live-turn" } : {}),
        }),
    (_path, signal, emit) => new Promise<void>((resolve) => {
      publish = emit;
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  function SteeredSurface() {
    const turn = useLiveConversation(agent, client, null);
    return (
      <>
        <button type="button" disabled={!turn.canStop}>Stop steered</button>
        <section aria-label="Timeline">
          <TimelineView
            items={turn.items}
            turnActive={turn.hasActiveWork}
            activeTurnStartedAt={turn.activeTurnStartedAt}
            serverClockOffsetMs={turn.serverClockOffsetMs}
          />
        </section>
      </>
    );
  }

  renderWithProviders(<SteeredSurface />, { wallNow: () => Date.parse("2026-12-15T00:00:10Z") });
  const timeline = within(screen.getByRole("region", { name: "Timeline" }));
  await timeline.findByText("Latest user steer");
  expect(timeline.getAllByText(/^Working/)).toHaveLength(1);
  expect(timeline.getAllByText(/^Worked/)).toHaveLength(2);
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Stop steered" }).disabled).toBe(false);

  entries = [
    { ...entries[0], status: "completed", ended_at: "2026-12-15T00:00:12Z" },
    { ...entries[1], status: "completed", ended_at: "2026-12-15T00:00:12Z" },
    { ...entries[2], status: "completed", ended_at: "2026-12-15T00:00:12Z" },
    {
      ...entries[3],
      status: "completed",
      ended_at: "2026-12-15T00:00:12Z",
      reply: "All steered inputs answered",
      reply_created_at: "2026-12-15T00:00:12Z",
    },
  ];
  act(() => publish?.({ kind: "timeline_head" }));
  await timeline.findByText("All steered inputs answered");
  expect(timeline.queryByText(/^Working/)).toBeNull();
  expect(timeline.getAllByText(/^Worked/)).toHaveLength(2);
});

it("keeps ticking the Working for Xs timer every second when a first tool call finishes at +1s while the turn remains running", async () => {
  vi.useFakeTimers();
  try {
    const startMs = Date.parse("2026-12-15T00:00:00Z");
    vi.setSystemTime(startMs + 1_000);
    const entries: LiveInboxTurn[] = [
      {
        ...inbox(80),
        inbox_id_decimal: "80",
        status: "running",
        input: "Run long job",
        input_source: "user",
        input_created_at: "2026-12-15T00:00:00Z",
        started_at: "2026-12-15T00:00:00Z",
        reply: null,
        cancel_requested: false,
        work_items: [
          {
            item_id: "fast-tool",
            kind: "agent_code",
            payload: "Quick check",
            started_at: "2026-12-15T00:00:00Z",
            ended_at: "2026-12-15T00:00:01Z",
          },
        ],
      },
      {
        ...inbox(81),
        inbox_id_decimal: "81",
        foreground_inbox_id: 80,
        status: "running",
        input: "Subagent status ping",
        input_source: "other",
        input_origin: "agent:0190a000-0000-7000-8000-000000000099",
        input_sender_alias: "99",
        input_created_at: "2026-12-15T00:00:01Z",
        started_at: "2026-12-15T00:00:01Z",
        reply: null,
        cancel_requested: false,
      },
    ];
    const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
    const client = createLiveChatClient(
      () => scope,
      (path) => Promise.resolve(path.endsWith("/questions")
        ? { open: [] }
        : path.endsWith("/steps")
          ? { goal: null, steps: [], updated_at: null, max_visible_items: 6 }
          : { entries: entries.toReversed(), next_cursor: null, server_now: "2026-12-15T00:00:01Z" }),
      (_path, signal) => new Promise<void>((resolve) => {
        signal.addEventListener("abort", () => resolve(), { once: true });
      }),
    );

    function ClockSurface() {
      const turn = useLiveConversation(agent, client, null);
      return (
        <section aria-label="Timeline">
          <TimelineView
            items={turn.items}
            turnActive={turn.hasActiveWork}
            activeTurnStartedAt={turn.activeTurnStartedAt}
            serverClockOffsetMs={turn.serverClockOffsetMs}
          />
        </section>
      );
    }

    renderWithProviders(<ClockSurface />, { wallNow: () => Date.now() });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const timeline = within(screen.getByRole("region", { name: "Timeline" }));
    expect(timeline.getByText("Working for 1s")).toBeTruthy();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(timeline.getByText("Working for 6s")).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

it("renders external display_to_user entries, quick-reply suggestions, persistent ask questions, and clears short unread conversations via unified chat_view", async () => {
  const externalAgent: LiveChatAgent = {
    agent: "0190a000-0000-7000-8000-000000009017",
    alias: "17",
    label: "Claude Duet",
    kind: "external",
    node: "mac-mini",
    harness: "claude_duet",
    status: "online",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: null },
    capabilities: {
      submit: true,
      stop: false,
      set_chat_visibility: true,
      advance_chat_seen: true,
      mark_chat_unread: true,
      clear_chat_unread: true,
    },
  };
  const priorTurn: LiveTurn = {
    ...inbox(1),
    inbox_id_decimal: "1",
    input: "Status check",
    input_source: "user",
    status: "completed",
    reply: "All checks nominal.",
    reply_created_at: "2026-12-15T07:59:00Z",
    publication_id_decimal: "8",
    publication_seq: "8",
  };
  const displayTurn: LiveTurn = {
    ...inbox(2),
    inbox_id_decimal: "2",
    input: "",
    input_source: "other",
    status: "completed",
    reply: "Ready for rollout approval.",
    reply_created_at: "2026-12-15T08:00:00Z",
    publication_id_decimal: "9",
    publication_seq: "9",
    entry_kind: "display_to_user",
    display_id: 9,
    suggestions: ["Approve rollout", "Abort"],
  };
  let openQuestions = [
    {
      id: 42,
      title: "Select target environment",
      content: "Choose where to deploy.",
      created_at: "2026-12-15T08:00:05Z",
      question: {
        type: "single_select" as const,
        allow_other: false as const,
        options: [
          { id: "staging", label: "Staging" },
          { id: "prod", label: "Production" },
        ],
      },
    },
  ];
  const answeredRequests: unknown[] = [];
  const viewCalls: unknown[] = [];
  const scope = { roster: null, liveAgents: new Map([[externalAgent.agent, externalAgent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path, _signal, body) => {
      if (path.includes("/questions/answers")) {
        answeredRequests.push(body);
        openQuestions = [];
        return Promise.resolve({ agent: externalAgent.agent, operation_key: (body as { operation_key: string }).operation_key, inbox_id: 3 });
      }
      if (path.endsWith("/questions")) return Promise.resolve({ open: openQuestions });
      if (path.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      if (path.endsWith("/view")) {
        viewCalls.push(body);
        return Promise.resolve({
          agent: externalAgent.agent,
          operation_key: (body as { operation_key: string }).operation_key,
          chat_view: { hidden: false, unread: false, seen_seq: "9", manual_unread_revision: null },
        });
      }
      return Promise.resolve({ entries: [displayTurn, priorTurn], next_cursor: null });
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  function ExternalSurface() {
    const turn = useLiveConversation(externalAgent, client, { storage: window.sessionStorage, subtle: crypto.subtle });
    const onReadingTail = useLiveReadState(externalAgent, turn.observedPublication, async (target, change) => {
      await client.changeChatView({ ...externalAgent, agent: target }, change);
    });
    return (
      <>
        <TimelineView
          key={`node:${externalAgent.agent}:0`}
          threadKey={`node:${externalAgent.agent}:0`}
          items={turn.items}
          loading={turn.loading}
          onReadingTail={onReadingTail}
        />
        <QuestionPanel
          agentId={externalAgent.agent}
          questions={turn.pendingQuestions}
          failed={turn.questionsFailed}
          answer={(body, key) => turn.answerQuestions(body, key)}
          onSettled={() => turn.refreshQuestions()}
          onChanged={(open) => turn.replaceQuestions(open)}
          answerable={turn.canSend}
        />
        <Composer
          diagnostics={{ warn: vi.fn(), error: vi.fn() }}
          mode={turn.canSend ? "idle" : "disabled"}
          canSend={turn.canSend}
          suggestions={turn.suggestions}
          onSend={(content, files, key, quote, delivery) => turn.submit(content, files, key, quote, delivery)}
          onStop={() => turn.stop()}
        />
      </>
    );
  }

  renderWithProviders(<ExternalSurface />, { wallNow: Date.now });
  expect(await screen.findByText("Ready for rollout approval.")).toBeTruthy();
  expect(screen.getByText("Status check")).toBeTruthy();
  const textarea = screen.getByRole("textbox", { name: "Message your agent" });
  expect(textarea.getAttribute("placeholder")).toBe("[1/2] Approve rollout");

  await waitFor(() => expect(viewCalls).toEqual([{
    action: "advance_chat_seen",
    up_to_seq: "9",
  }]));

  expect(await screen.findByRole("heading", { name: "Select target environment" })).toBeTruthy();
  fireEvent.click(screen.getByRole("radio", { name: /Staging/ }));
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));

  await waitFor(() => expect(answeredRequests).toHaveLength(1));
});

it("loads live steps, refreshes them on SSE wakeups, and hides cleanly on 404/405 legacy hosts", async () => {
  let stepsSnapshot: {
    goal: string | null;
    steps: { title: string; status: string; status_changed_at: string }[];
    updated_at: string | null;
    max_visible_items: number;
  } | { status: 404 | 405 } = {
    goal: "Inspect the host and run tests",
    steps: [
      { title: "Inspect host", status: "done", status_changed_at: "2026-12-15T09:00:00Z" },
      { title: "Run tests", status: "in_progress", status_changed_at: "2026-12-15T09:01:00Z" },
    ],
    updated_at: "2026-12-15T09:01:00Z",
    max_visible_items: 6,
  };
  let emit: ((frame: LiveChatFrame) => void) | undefined;
  let timelineReads = 0;
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      if (path.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.endsWith("/steps")) {
        if ("status" in stepsSnapshot) {
          return Promise.reject(new ApiError(stepsSnapshot.status, "Legacy host"));
        }
        return Promise.resolve(stepsSnapshot);
      }
      timelineReads += 1;
      return Promise.resolve({ entries: [initial], next_cursor: null });
    },
    (_path, signal, push) => new Promise<void>((resolve) => {
      emit = push;
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  function StepsSurface() {
    const turn = useLiveConversation(agent, client, { storage: window.sessionStorage, subtle: crypto.subtle });
    return (
      <>
        <div data-testid="steps-notice">{turn.status}</div>
        <AgentStepsCard snapshot={turn.steps} />
      </>
    );
  }

  renderWithProviders(<StepsSurface />, { wallNow: Date.now });
  expect(await screen.findByText("Run tests")).toBeTruthy();
  expect(screen.getByTestId("steps-notice").childElementCount).toBe(0);
  const initialTimelineReads = timelineReads;

  stepsSnapshot = {
    goal: "Inspect the host and run tests",
    steps: [
      { title: "Inspect host", status: "done", status_changed_at: "2026-12-15T09:00:00Z" },
      { title: "Waiting for CI to finish", status: "in_progress", status_changed_at: "2026-12-15T09:02:00Z" },
    ],
    updated_at: "2026-12-15T09:02:00Z",
    max_visible_items: 6,
  };
  act(() => emit?.({ kind: "steps_updated" }));
  expect(await screen.findByText("Waiting for CI to finish")).toBeTruthy();
  expect(timelineReads).toBe(initialTimelineReads);

  stepsSnapshot = {
    goal: "Inspect the host and run tests",
    steps: [
      { title: "Inspect host", status: "done", status_changed_at: "2026-12-15T09:00:00Z" },
      { title: "Run tests", status: "done", status_changed_at: "2026-12-15T09:03:00Z" },
    ],
    updated_at: "2026-12-15T09:03:00Z",
    max_visible_items: 6,
  };
  act(() => emit?.({ kind: "timeline_head" }));
  await waitFor(() => expect(screen.queryByText("Waiting for CI to finish")).toBeNull());
  expect(screen.getByText("Run tests")).toBeTruthy();

  stepsSnapshot = { status: 404 };
  act(() => emit?.({ kind: "steps_updated" }));
  await waitFor(() => expect(screen.queryByTestId("agent-steps")).toBeNull());
  expect(screen.getByTestId("steps-notice").childElementCount).toBe(0);

  stepsSnapshot = { status: 405 };
  act(() => emit?.({ kind: "steps_updated" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
});

it("fetches past steered running head pages to include the cohort root on initial load and SSE refresh", async () => {
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const queries: (string | null)[] = [];
  let publish: ((frame: LiveChatFrame) => void) | undefined;
  let rootWorkItems: NonNullable<LiveInboxTurn["work_items"]> = [
    {
      item_id: "chat-1",
      kind: "agent_chat",
      payload: "First root reply",
      user_facing: true,
      created_at: "2026-12-15T00:00:01Z",
    },
  ];
  const steeredEntries: LiveTurn[] = [
    {
      ...inbox(65),
      inbox_id_decimal: "65",
      foreground_inbox_id: 51,
      status: "running",
      input: "Second steer",
      input_source: "user",
      input_created_at: "2026-12-15T00:00:03Z",
      started_at: "2026-12-15T00:00:03Z",
      reply: null,
      cancel_requested: false,
      work_items: [],
    },
    {
      ...inbox(64),
      inbox_id_decimal: "64",
      foreground_inbox_id: 51,
      status: "running",
      input: "First steer",
      input_source: "user",
      input_created_at: "2026-12-15T00:00:02Z",
      started_at: "2026-12-15T00:00:02Z",
      reply: null,
      cancel_requested: false,
      work_items: [],
    },
  ];
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      const url = new URL(path, "https://fixture.test");
      if (url.pathname.endsWith("/questions")) return Promise.resolve({ open: [] });
      if (url.pathname.endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      const before = url.searchParams.get("before");
      queries.push(before);
      if (before === "seq1:64") {
        return Promise.resolve({
          entries: [
            {
              ...inbox(51),
              inbox_id_decimal: "51",
              status: "running",
              input: "Cohort root request",
              input_source: "user",
              input_created_at: "2026-12-15T00:00:00Z",
              started_at: "2026-12-15T00:00:00Z",
              reply: null,
              cancel_requested: false,
              work_items: rootWorkItems,
            },
          ],
          next_cursor: null,
        } satisfies LiveTimelinePage);
      }
      return Promise.resolve({
        entries: steeredEntries,
        next_cursor: "seq1:64",
      } satisfies LiveTimelinePage);
    },
    (_path, signal, emit) => new Promise<void>((resolve) => {
      publish = emit;
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );

  renderWithProviders(<ConversationStatus client={client} />, { wallNow: Date.now });
  expect(await screen.findByText("First root reply")).toBeTruthy();
  expect(queries).toEqual([null, "seq1:64"]);

  rootWorkItems = [
    ...rootWorkItems,
    {
      item_id: "chat-2",
      kind: "agent_chat",
      payload: "Second root reply",
      user_facing: true,
      created_at: "2026-12-15T00:00:04Z",
    },
  ];
  act(() => publish?.({ kind: "timeline_head" }));
  expect(await screen.findByText("Second root reply")).toBeTruthy();
  expect(queries).toEqual([null, "seq1:64", null, "seq1:64"]);
});

it("fetches older head pages on legacy hosts omitting foreground_inbox_id when head entries are workless running turns", async () => {
  const queries: (string | null)[] = [];
  renderTurn(initial, {
    timeline: (path) => {
      const before = new URL(path, "https://fixture.test").searchParams.get("before");
      queries.push(before);
      if (before === "seq1:64") {
        return Promise.resolve({
          entries: [
            {
              ...inbox(51),
              inbox_id_decimal: "51",
              status: "running",
              input: "Legacy cohort root",
              input_source: "user",
              input_created_at: "2026-12-15T00:00:00Z",
              started_at: "2026-12-15T00:00:00Z",
              reply: null,
              cancel_requested: false,
              work_items: [
                {
                  item_id: "chat-legacy",
                  kind: "agent_chat",
                  payload: "Legacy root reply",
                  user_facing: true,
                  created_at: "2026-12-15T00:00:01Z",
                },
              ],
            },
          ],
          next_cursor: null,
        } satisfies LiveTimelinePage);
      }
      return Promise.resolve({
        entries: [
          {
            ...inbox(65),
            inbox_id_decimal: "65",
            status: "running",
            input: "Legacy second steer",
            input_source: "user",
            input_created_at: "2026-12-15T00:00:03Z",
            started_at: "2026-12-15T00:00:03Z",
            reply: null,
            cancel_requested: false,
            work_items: [],
          },
          {
            ...inbox(64),
            inbox_id_decimal: "64",
            status: "running",
            input: "Legacy first steer",
            input_source: "user",
            input_created_at: "2026-12-15T00:00:02Z",
            started_at: "2026-12-15T00:00:02Z",
            reply: null,
            cancel_requested: false,
            work_items: [],
          },
        ],
        next_cursor: "seq1:64",
      } satisfies LiveTimelinePage);
    },
  });

  expect(await screen.findByText("Legacy root reply")).toBeTruthy();
  expect(queries).toEqual([null, "seq1:64"]);
});

it.each([
  {
    name: "completed turn",
    entry: { ...initial, ...inbox(11), reply: "Single page completed answer" },
    expectedText: "Single page completed answer",
  },
  {
    name: "running turn with work_items",
    entry: {
      ...initial,
      ...inbox(11),
      inbox_id_decimal: "11",
      status: "running" as const,
      reply: null,
      work_items: [{ item_id: "w-1", kind: "agent_code" as const, payload: "Running step" }],
    },
    expectedText: "Running step",
  },
])("makes only 1 timeline request for a normal non-steered $name", async ({ entry, expectedText }) => {
  let timelineRequests = 0;
  renderTurn(entry, {
    timeline: () => {
      timelineRequests += 1;
      return Promise.resolve({ entries: [entry], next_cursor: "seq1:11" });
    },
  });
  expect(await screen.findByText(expectedText)).toBeTruthy();
  expect(timelineRequests).toBe(1);
});

it("stops head continuation cleanly after 8 pages", async () => {
  const queries: (string | null)[] = [];
  renderTurn(initial, {
    timeline: (path) => {
      const before = new URL(path, "https://fixture.test").searchParams.get("before");
      queries.push(before);
      const id = before === null ? 100 : Number(before.split(":")[1]) - 1;
      return Promise.resolve({
        entries: [
          {
            ...inbox(id),
            foreground_inbox_id: 51,
            status: "running",
            input: `Steered message ${id}`,
            input_source: "user",
            reply: null,
            cancel_requested: false,
            work_items: [],
          },
        ],
        next_cursor: `seq1:${id}`,
      } satisfies LiveTimelinePage);
    },
  });

  expect(await screen.findByText("Steered message 100")).toBeTruthy();
  expect(await screen.findByText("Steered message 93")).toBeTruthy();
  expect(queries).toHaveLength(8);
  expect(queries).toEqual([
    null,
    "seq1:100",
    "seq1:99",
    "seq1:98",
    "seq1:97",
    "seq1:96",
    "seq1:95",
    "seq1:94",
  ]);
});
