import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import type { ComponentType } from "react";
import { expect, it, vi } from "vitest";

import { TimelineView } from "@/components/timeline";
import { formatAbsolute } from "@/lib/format/time";
import { createLiveChatClient, type LiveChatClient, type LiveChatFrame } from "@/lib/transport/frozen-chat/live";
import { ApiError } from "@/lib/transport/api";
import type { LiveChatAgent, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";
import { renderWithProviders } from "@/test-support/render";

import { useLiveConversation } from "./view";

const agent: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001",
  alias: "228",
  generation: 0,
  node: "mini",
  harness: "claude_code",
  capabilities: { submit: true, stop: true },
};

const initial: LiveTurn = {
  inbox_id: 1,
  inbox_id_decimal: "1",
  generation: 0,
  input: "A current message",
  input_source: "operator",
  status: "completed",
  reply: "The complete answer",
  cancel_requested: false,
};

function ConversationStatus({ client, row = agent }: { client: LiveChatClient; row?: LiveChatAgent }) {
  const turn = useLiveConversation(row, client, { storage: window.sessionStorage, subtle: crypto.subtle });
  return (
    <>
      {turn.items.map(({ item_id, ownerSendNotSubmitted, payload }) => (
        <div key={item_id} data-testid="conversation-item" data-not-submitted={ownerSendNotSubmitted}>{payload}</div>
      ))}
      <div data-testid="turn-notice">{turn.status}</div>
      <button type="button" disabled={!turn.canStop} onClick={turn.stop}>Stop test turn</button>
      <button type="button" disabled={!turn.canSend}>Send test message</button>
      {turn.hasMoreOlder && <button type="button" onClick={() => turn.loadOlder(true)}>Load earlier test messages</button>}
    </>
  );
}

function renderTurn(
  entry: LiveTurn,
  { cancel, timeline, Surface = ConversationStatus }: {
    cancel?: () => Promise<unknown>;
    timeline?: () => Promise<unknown>;
    Surface?: ComponentType<{ client: LiveChatClient }>;
  } = {},
) {
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      if (path.includes("/cancel?") && cancel) return cancel();
      if (path.includes("/questions?")) return Promise.resolve({ open: [] });
      return timeline ? timeline() : Promise.resolve({ entries: [entry], next_before_id: null });
    },
    (_path, signal) => new Promise<void>((resolve) => {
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

it("shows both Owner message times in the original hover and touch footers", async () => {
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
    const stamp = screen.getByText(formatAbsolute(time, { weekday: true }));
    expect(stamp.closest("[data-message-role]")?.getAttribute("data-message-role")).toBe(role);
    const footer = stamp.closest('[data-testid="card-chrome"]');
    expect(footer?.classList.contains("group-hover/msgcard:opacity-100")).toBe(true);
    expect(footer?.classList.contains("opacity-0")).toBe(true);
    fireEvent.pointerDown(screen.getByTestId(body), { pointerType: "touch" });
    expect(footer?.classList.contains("opacity-100")).toBe(true);
  }
});

it("keeps counting Owner work across SSE updates and freezes the proven duration", async () => {
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  const startedAt = "2026-12-14T03:10:00Z";
  const clockSkewMs = 20_000;
  vi.setSystemTime(Date.parse(startedAt) + clockSkewMs);
  let entry: LiveTurn = { ...initial, status: "running", reply: null, started_at: startedAt };
  let publish: ((frame: LiveChatFrame) => void) | undefined;
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const client = createLiveChatClient(
    () => scope,
    (path) => Promise.resolve(path.includes("/questions?") ? { open: [] } : {
      entries: [entry], next_before_id: null, server_now: new Date(Date.now() - clockSkewMs).toISOString(),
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
    ] satisfies NonNullable<LiveTurn["work_items"]>) {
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
  { status: "reconciliation_required", failure_reason: "execution_uncertain" },
  { status: "failed", failure_reason: "not_submitted", input_source: "other" },
] as const)("keeps the message and composer without showing $failure_reason", async (terminal) => {
  renderTurn({ ...initial, ...terminal, reply: null });
  expect((await screen.findByText(initial.input)).getAttribute("data-not-submitted")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
  expect(screen.getByRole("button", { name: "Send test message" }).hasAttribute("disabled")).toBe(false);
});

it("flags the operator message that did not reach the harness and keeps sending available", async () => {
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

it("reports when stopping leaves a turn to review", async () => {
  renderTurn({ ...initial, status: "reconciliation_required", cancel_requested: true, reply: null });
  expect((await screen.findByRole("alert")).textContent).toBe(
    "The stop was requested. This turn may have produced effects and needs reconciliation.",
  );
});

it("submits a stop once and keeps the composer clear after confirmation", async () => {
  let stops = 0;
  const { queryClient } = renderTurn({ ...initial, status: "running", reply: null }, { cancel: () => {
    stops += 1;
    return Promise.resolve({ ...initial, agent: agent.agent, status: "running", cancel_requested: true });
  } });
  await screen.findByText(initial.input);
  const stop = screen.getByRole("button", { name: "Stop test turn" });
  fireEvent.click(stop);
  await waitFor(() => expect(stops).toBe(1));
  await waitFor(() => expect(queryClient.isMutating()).toBe(0));
  expect(stop.hasAttribute("disabled")).toBe(true);
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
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
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      const url = new URL(path, "https://fixture.test");
      if (url.pathname.endsWith("/questions")) return Promise.resolve({ open: [] });
      const query = url.searchParams;
      queries.push(query);
      const prior = query.get("before_prior_id");
      if (prior === "older:1") return Promise.resolve({
        entries: [], next_before_id: null, next_before_prior_id: null, prior_messages: [
          { id: "a".repeat(64), role: "user", content: "Oldest fixture message", created_at: "2026-01-15T08:00:00Z" },
        ],
      });
      const before = query.get("before_id");
      if (before === "2") return Promise.resolve({
        entries: [initial], next_before_id: null, next_before_prior_id: "older:1", prior_messages: [
          { id: "b".repeat(64), role: "assistant", content: "Newest old fixture message", created_at: "2026-01-15T08:00:01Z" },
        ],
      });
      return Promise.resolve({ entries: [{ ...initial, inbox_id: 2, inbox_id_decimal: "2", input: "Latest live question" }], next_before_id: 2 });
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  const { queryClient } = renderWithProviders(<ConversationStatus client={client} />, { wallNow: Date.now });
  await screen.findByText("Latest live question");
  expect(screen.queryByText("Newest old fixture message")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Load earlier test messages" }));
  await screen.findByText("Newest old fixture message");
  expect(screen.queryByText("Oldest fixture message")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Load earlier test messages" }));
  await screen.findByText("Oldest fixture message");
  expect(screen.getAllByTestId("conversation-item").slice(0, 3).map((row) => row.textContent))
    .toEqual(["Oldest fixture message", "Newest old fixture message", "A current message"]);
  expect(queries.map((query) => [query.get("before_id"), query.get("before_prior_id")])).toEqual([
    [null, "latest"], ["2", "latest"], [null, "older:1"],
  ]);

  await act(() => queryClient.invalidateQueries({ queryKey: ["original-chat", "live-timeline"] }));
  expect(screen.getAllByText("Oldest fixture message")).toHaveLength(1);
  expect(queries.filter((query) => query.get("before_prior_id") === "older:1")).toHaveLength(1);
});

it("retains reply text across work updates and drops it on settle, reset or Agent switch", async () => {
  const nextAgent: LiveChatAgent = { ...agent, agent: "0190a000-0000-7000-8000-000000000002", alias: "229" };
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent], [nextAgent.agent, nextAgent]]) };
  let entry: LiveTurn = { ...initial, status: "running", reply: null };
  const listeners = new Map<string, (frame: LiveChatFrame) => void>();
  const client = createLiveChatClient(
    () => scope,
    (path) => Promise.resolve(path.includes("/questions?")
      ? { open: [] }
      : { entries: path.includes(agent.agent) ? [entry] : [], next_before_id: null }),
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

  act(() => emit({ kind: "reset" }));
  expect(screen.queryByText("One two")).toBeNull();
  act(() => emit({ ...draft, text: "Before settle" }));
  expect(screen.getByText("Before settle")).toBeTruthy();
  entry = { ...initial, work_items: [{ item_id: "read", kind: "agent_code", payload: "Read file" }] };
  act(() => emit({ kind: "timeline_head" }));
  await screen.findByText("The complete answer");
  expect(screen.queryByText("Before settle")).toBeNull();

  entry = { ...entry, status: "running", reply: null };
  act(() => emit({ kind: "timeline_head" }));
  await waitFor(() => expect(screen.queryByText("The complete answer")).toBeNull());
  act(() => emit({ ...draft, text: "Before switch" }));
  expect(screen.getByText("Before switch")).toBeTruthy();
  rerender(<ConversationStatus client={client} row={nextAgent} />);
  expect(screen.queryByText("Before switch")).toBeNull();
  act(() => emit({ ...draft, text: "Late from old owner" }));
  expect(screen.queryByText("Late from old owner")).toBeNull();
  rerender(<ConversationStatus client={client} />);
  await screen.findByText(initial.input);
  expect(screen.queryByText("Before switch")).toBeNull();
});
