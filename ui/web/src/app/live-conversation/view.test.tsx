import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { expect, it } from "vitest";

import { createLiveChatClient, type LiveChatClient } from "@/lib/transport/frozen-chat/live";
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

function ConversationStatus({ client }: { client: LiveChatClient }) {
  const turn = useLiveConversation(agent, client, { storage: window.sessionStorage, subtle: crypto.subtle });
  return (
    <>
      {turn.items.map(({ item_id, payload }) => <div key={item_id} data-testid="conversation-item">{payload}</div>)}
      <div data-testid="turn-notice">{turn.status}</div>
      <button type="button" disabled={!turn.canStop} onClick={turn.stop}>Stop test turn</button>
      <button type="button" disabled={!turn.canSend}>Send test message</button>
      {turn.hasMoreOlder && <button type="button" onClick={() => turn.loadOlder(true)}>Load earlier test messages</button>}
    </>
  );
}

function renderTurn(
  entry: LiveTurn,
  { cancel, timeline }: { cancel?: () => Promise<unknown>; timeline?: () => Promise<unknown> } = {},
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
  return renderWithProviders(<ConversationStatus client={client} />);
}

it("shows the answer without a separate success status", async () => {
  renderTurn(initial);
  expect(await screen.findByText("The complete answer")).toBeTruthy();
  expect(screen.getByTestId("turn-notice").childElementCount).toBe(0);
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
  { status: "failed", failure_reason: "not_submitted" },
  { status: "reconciliation_required", failure_reason: "execution_uncertain" },
] as const)("keeps the message and composer without showing $failure_reason", async (terminal) => {
  renderTurn({ ...initial, ...terminal, reply: null });
  expect(await screen.findByText(initial.input)).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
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
  const { queryClient } = renderWithProviders(<ConversationStatus client={client} />);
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
