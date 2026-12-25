import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { LiveChatViewProvider } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";

import {
  handlers,
  installMenuPolyfills,
  resetSidebarTestState,
  wrap,
} from "./sidebar-test-mock";

// meiva:note
// Every input arrives as a value and no module is replaced: the roster through props, the
// drawer/search selection through the store, and the viewport through the fake browser.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md

import { AgentSidebar } from "../index";

beforeAll(installMenuPolyfills);
afterEach(cleanup);
beforeEach(resetSidebarTestState);

it("selects an authorized live row by UUID", () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  wrap(<AgentSidebar {...handlers} liveAgents={[{ agent, label: "Live test agent" }]} />);

  const liveRow = screen.getByRole("button", { name: "Live test agent" });
  fireEvent.click(liveRow);
  expect(useStore.getState().activeId).toBe(agent);
  expect(liveRow.getAttribute("aria-current")).toBe("true");
  expect(useStore.getState().mobileSidebarOpen).toBe(false);
});

it("keeps the signed numeric bookmark when selecting a live-only sidebar row", () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  wrap(<AgentSidebar {...handlers} liveAgents={[{ agent, alias: "2101" }]} />);

  const liveRow = screen.getByRole("button", { name: "#2101" });
  fireEvent.click(liveRow);
  expect(useStore.getState().activeId).toBe(2101);
  expect(liveRow.getAttribute("aria-current")).toBe("true");
});

it("shows the question mark instead of the unread bar while a question is open", () => {
  wrap(
    <AgentSidebar
      {...handlers}
      liveAgents={[{
        agent: "0190a000-0000-7000-8000-000000000408", alias: "308", label: "Asking",
        chat_view: { hidden: false, unread: true, seen_seq: "1", manual_unread_revision: null, has_open_question: true },
      }]}
    />,
  );
  expect(screen.getByRole("img", { name: "Waiting for your answer" }).getAttribute("data-testid")).toBe("attention-question");
  expect(screen.queryByTestId("attention-bar")).toBeNull();
});

it("groups authorized agents by parent and sorts each branch by alias, highest first", () => {
  const roster = [
    { agent: "0190a000-0000-7000-8000-000000000001", alias: "305", label: "Studio", parent: { agent: "0190a000-0000-7000-8000-000000000002" }, active_descendants_count: 1 },
    { agent: "0190a000-0000-7000-8000-000000000002", alias: "211", label: "Parent" },
    { agent: "0190a000-0000-7000-8000-000000000003", alias: "6101", parent: { agent: "0190a000-0000-7000-8000-000000000002" } },
    { agent: "0190a000-0000-7000-8000-000000000004", alias: "2101", parent: { agent: "0190a000-0000-7000-8000-000000000002" } },
    { agent: "0190a000-0000-7000-8000-000000000005", alias: "47", parent: { agent: "0190a000-0000-7000-8000-000000000012", alias: "12" } },
  ] as const;
  const { container } = wrap(
    <AgentSidebar {...handlers} liveAgents={roster} onInspectLiveActivity={vi.fn()} />,
  );
  const parent = container.querySelector('li[data-live-agent-alias="211"]');
  const children = [...(parent?.querySelectorAll("[data-live-agent-alias]") ?? [])];
  expect(children.map((element) => element.getAttribute("data-live-agent-alias"))).toEqual(["6101", "2101", "305"]);
  expect(screen.getByRole("button", { name: "#305 · Studio" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "1 active descendant" }).closest("li")?.getAttribute("data-live-agent-alias")).toBe("305");
  expect(screen.queryByText("#12")).toBeNull();
  expect(screen.queryByRole("button", { name: /open inspector for/i })).toBeNull();
  expect(screen.queryByRole("button", { name: /collapse #211/i })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Search agents" }));
  const results = within(screen.getByRole("dialog", { name: "Search agents" }));
  expect(results.getAllByRole("button").map((button) => button.textContent))
    .toEqual(["#6101", "#2101", "#305 · Studio", "#211 · Parent", "#47"]);
  fireEvent.change(results.getByRole("searchbox"), { target: { value: "Studio" } });
  expect(results.queryByRole("button", { name: "#6101" })).toBeNull();
  expect(results.getByRole("button", { name: "#305 · Studio" })).toBeTruthy();
  fireEvent.click(screen.getByTestId("search-overlay-backdrop"));
  fireEvent.click(screen.getByRole("button", { name: "#305 · Studio" }));
  expect(useStore.getState().activeId).toBe(305);
});

it("leaves a hidden Agent out of the tree and the search, keeping its visible child", () => {
  const parent = "0190a000-0000-7000-8000-000000000001";
  wrap(<AgentSidebar {...handlers} liveAgents={[
    {
      agent: parent, alias: "211",
      chat_view: { hidden: true, unread: false, seen_seq: "0", manual_unread_revision: null, has_open_question: false },
    },
    { agent: "0190a000-0000-7000-8000-000000000002", alias: "305", parent: { agent: parent } },
  ]} />);

  expect(screen.queryByRole("button", { name: "#211" })).toBeNull();
  expect(screen.getByRole("button", { name: "#305" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Search agents" }));
  const results = within(screen.getByRole("dialog", { name: "Search agents" }));
  expect(results.getAllByRole("button").map((button) => button.textContent)).toEqual(["#305"]);
});

it("skips multiple hidden roster rows and keeps the branches under them", () => {
  const root = "0190a000-0000-7000-8000-000000000101";
  const first = "0190a000-0000-7000-8000-000000000102";
  const second = "0190a000-0000-7000-8000-000000000103";
  const child = "0190a000-0000-7000-8000-000000000104";
  const hidden = { hidden: true, unread: false, seen_seq: "0", manual_unread_revision: null, has_open_question: false };
  wrap(<AgentSidebar {...handlers} liveAgents={[
    { agent: root, alias: "1" },
    { agent: first, alias: "2", parent: { agent: root }, chat_view: hidden },
    { agent: second, alias: "3", parent: { agent: first }, chat_view: hidden },
    { agent: child, alias: "4", parent: { agent: second } },
  ]} />);

  const parentOfChild = () => screen.getByRole("button", { name: "#4" }).closest("li")?.parentElement?.closest("li");
  expect(parentOfChild()).toBe(screen.getByRole("button", { name: "#1" }).closest("li"));
  expect(screen.queryByText("#2")).toBeNull();
  expect(screen.queryByText("#3")).toBeNull();
  expect(screen.queryByRole("button", { name: "Show hidden agents" })).toBeNull();
});

it("dispatches sidebar actions while still rendering the supplied roster snapshot", async () => {
  const agent = "0190a000-0000-7000-8000-000000002101" as const;
  const pending = new Promise<void>(() => undefined);
  const updateView = vi.fn().mockReturnValue(pending);
  const roster = [{
    agent,
    alias: "2101",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: "19", has_open_question: false },
    capabilities: { stop: false },
  }] as const;

  wrap(
    <LiveChatViewProvider value={{ agents: roster, updateView, loading: false }}>
      <AgentSidebar {...handlers} liveAgents={roster} />
    </LiveChatViewProvider>,
    { activeId: 2101 },
  );

  // Clicking an already-selected manually unread row requests a clear for its snapshot revision.
  fireEvent.click(screen.getByRole("button", { name: "#2101" }));
  expect(updateView).toHaveBeenNthCalledWith(1, agent, {
    action: "clear_chat_unread",
    observed_revision: "19",
  });

  // Even while the first request is still pending, context-menu actions remain enabled and dispatch immediately.
  fireEvent.contextMenu(screen.getByRole("button", { name: "#2101" }));
  const markUnread = await screen.findByRole("menuitem", { name: "Mark as unread" });
  expect(markUnread.getAttribute("aria-disabled")).toBeNull();
  fireEvent.click(markUnread);
  expect(updateView).toHaveBeenNthCalledWith(2, agent, { action: "mark_chat_unread" });

  fireEvent.contextMenu(screen.getByRole("button", { name: "#2101" }));
  const hide = await screen.findByRole("menuitem", { name: "Hide" });
  expect(hide.getAttribute("aria-disabled")).toBeNull();
  fireEvent.click(hide);
  expect(updateView).toHaveBeenNthCalledWith(3, agent, { action: "set_chat_visibility", hidden: true });
  fireEvent.click(screen.getByRole("button", { name: "#2101" }));
  expect(updateView).toHaveBeenNthCalledWith(4, agent, { action: "clear_chat_unread", observed_revision: "19" });
});

it("does not clear unread when clicking a row while the document is hidden", () => {
  const agent = "0190a000-0000-7000-8000-000000002104" as const;
  const updateView = vi.fn().mockResolvedValue(undefined);
  const beginReading = vi.fn();
  const roster = [{
    agent,
    alias: "2104",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: "22", has_open_question: false },
    capabilities: { stop: false },
  }] as const;

  const original = Object.getOwnPropertyDescriptor(document, "visibilityState");
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
  try {
    wrap(
      <LiveChatViewProvider value={{ agents: roster, updateView, beginReading, loading: false }}>
        <AgentSidebar {...handlers} liveAgents={roster} />
      </LiveChatViewProvider>,
      { activeId: null },
    );
    fireEvent.click(screen.getByRole("button", { name: "#2104" }));
    expect(updateView).not.toHaveBeenCalled();
    expect(beginReading).not.toHaveBeenCalled();
  } finally {
    if (original) Object.defineProperty(document, "visibilityState", original);
  }
});

it("roots a child of a missing parent even when a live agent has the same alias", () => {
  const parent = { agent: "0190a000-0000-7000-8000-000000000101", alias: "1", label: "Original parent" } as const;
  const other = {
    agent: "0190a000-0000-7000-8000-000000000102", alias: "1", label: "External Duet", kind: "external",
  } as const;
  const child = {
    agent: "0190a000-0000-7000-8000-000000000103", alias: "2",
    parent: { agent: parent.agent, alias: parent.alias },
  } as const;
  const { rerender } = wrap(<AgentSidebar {...handlers} liveAgents={[other, child]} />);

  expect(screen.queryByText("#1")).toBeNull();
  const childRow = screen.getByRole("button", { name: "#2" }).closest("li");
  expect(childRow?.parentElement?.closest("li")).toBeNull();
  const otherRow = screen.getByRole("button", { name: "#1 · External Duet" }).closest("li") as HTMLElement;
  expect(within(otherRow).queryByRole("button", { name: "#2" })).toBeNull();

  rerender(<AgentSidebar {...handlers} liveAgents={[other, child, parent]} />);
  const parentRow = screen.getByRole("button", { name: "#1 · Original parent" }).closest("li") as HTMLElement;
  expect(within(parentRow).getByRole("button", { name: "#2" })).toBeTruthy();
  expect(screen.queryByText("#1")).toBeNull();
});

describe("Inline agent rename", () => {

  it("cancels on Escape, skips unchanged blur, rejects control characters, and toasts errors", async () => {
    const agent = "0190a000-0000-7000-8000-000000000092" as const;
    const setLabel = vi.fn().mockRejectedValue(new Error("boom"));
    const roster = [{ agent, alias: "92", label: "Worker" }] as const;

    wrap(
      <LiveChatViewProvider value={{ agents: roster, setLabel, loading: false }}>
        <AgentSidebar {...handlers} liveAgents={roster} />
      </LiveChatViewProvider>,
    );

    // Double-click enters rename immediately and focuses the input.
    fireEvent.doubleClick(screen.getByRole("button", { name: "#92 · Worker" }));
    let input = screen.getByRole<HTMLInputElement>("textbox", { name: "Rename agent" });
    expect(document.activeElement).toBe(input);

    fireEvent.change(input, { target: { value: "Canceled" } });
    fireEvent.keyDown(input, { key: "Escape" });
    fireEvent.blur(input);
    expect(setLabel).not.toHaveBeenCalled();

    // Unchanged value on blur sends no request.
    fireEvent.doubleClick(screen.getByRole("button", { name: "#92 · Worker" }));
    input = screen.getByRole<HTMLInputElement>("textbox", { name: "Rename agent" });
    fireEvent.change(input, { target: { value: "  Worker  " } });
    fireEvent.blur(input);
    expect(setLabel).not.toHaveBeenCalled();

    // Control character is rejected client-side with a toast.
    fireEvent.doubleClick(screen.getByRole("button", { name: "#92 · Worker" }));
    input = screen.getByRole<HTMLInputElement>("textbox", { name: "Rename agent" });
    fireEvent.change(input, { target: { value: "Bad\u0007Name" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(setLabel).not.toHaveBeenCalled();
    expect(useStore.getState().toast).toContain("control characters");
    fireEvent.keyDown(input, { key: "Escape" });

    // Blur commit surfaces rejection toast.
    fireEvent.doubleClick(screen.getByRole("button", { name: "#92 · Worker" }));
    input = screen.getByRole<HTMLInputElement>("textbox", { name: "Rename agent" });
    fireEvent.change(input, { target: { value: "Renamed" } });
    fireEvent.blur(input);
    expect(setLabel).toHaveBeenCalledWith(agent, "Renamed");
    await act(async () => {
      await Promise.resolve();
    });
    expect(useStore.getState().toast).toContain("Could not rename agent");
  });
});

describe("Agent fork menu and dialog", () => {
  it("schedules Fork at turn end while running, and navigates immediately when idle", async () => {
    const idleId = "0190a000-0000-7000-8000-000000000101" as const;
    const runningId = "0190a000-0000-7000-8000-000000000102" as const;
    const childId = "0190a000-0000-7000-8000-000000000103" as const;
    const scheduledChildId = "0190a000-0000-7000-8000-000000000104" as const;
    const fork = vi.fn()
      .mockResolvedValueOnce({
        agent: scheduledChildId,
        alias: null,
        node: "air",
        harness: "codex",
        model: "gpt-6.2-sol",
        label: "Fork of BusySource",
        fork_source_agent: runningId,
        status: "scheduled",
      })
      .mockResolvedValueOnce({
        agent: childId,
        alias: "103",
        node: "air",
        harness: "codex",
        model: "gpt-6.2-sol",
        label: "Branch B",
        fork_source_agent: idleId,
        status: "forked",
      });
    const roster = [
      { agent: idleId, alias: "101", label: "IdleSource", node: "air", harness: "codex", status: "idling", working: false },
      { agent: runningId, alias: "102", label: "BusySource", node: "air", harness: "codex", status: "running", working: true },
    ] as const;

    wrap(
      <LiveChatViewProvider value={{ agents: roster, fork, loading: false }}>
        <AgentSidebar {...handlers} liveAgents={roster} />
      </LiveChatViewProvider>,
    );

    // Running row enables Fork (at turn end), submits scheduled fork, and shows toast without navigating.
    fireEvent.contextMenu(screen.getByRole("button", { name: "#102 · BusySource Working" }));
    const busyItem = await screen.findByRole("menuitem", { name: "Fork (at turn end)" });
    expect(busyItem.getAttribute("data-disabled")).toBeNull();
    fireEvent.click(busyItem);

    const busyDialog = await screen.findByRole("dialog", { name: "Fork #102 · BusySource" });
    expect(within(busyDialog).getByText("Runs automatically when the current turn ends.")).toBeTruthy();
    await act(async () => {
      fireEvent.click(within(busyDialog).getByRole("button", { name: "Schedule fork" }));
      await Promise.resolve();
    });
    expect(fork).toHaveBeenNthCalledWith(1, runningId, { label: "" });
    expect(useStore.getState().activeId).toBeNull();
    expect(useStore.getState().toast).toBe("Fork scheduled for the end of the current turn");

    // Idle row enables Fork, opens ForkDialog, submits, and selects the forked agent immediately.
    fireEvent.contextMenu(screen.getByRole("button", { name: "#101 · IdleSource" }));
    const idleItem = await screen.findByRole("menuitem", { name: "Fork" });
    expect(idleItem.getAttribute("data-disabled")).toBeNull();
    fireEvent.click(idleItem);

    const dialog = await screen.findByRole("dialog", { name: "Fork #101 · IdleSource" });
    fireEvent.change(within(dialog).getByLabelText("Fork label"), { target: { value: "Branch B" } });
    fireEvent.change(within(dialog).getByLabelText("Initial prompt"), { target: { value: "Try approach B" } });
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Fork" }));
      await Promise.resolve();
    });
    expect(fork).toHaveBeenNthCalledWith(2, idleId, { label: "Branch B", prompt: "Try approach B" });
    expect(useStore.getState().activeId).toBe(103);
  });

  it("shows Forked from lineage in the hover card", () => {
    vi.useFakeTimers();
    try {
      const sourceId = "0190a000-0000-7000-8000-000000000201" as const;
      const childId = "0190a000-0000-7000-8000-000000000202" as const;
      const roster = [
        { agent: sourceId, alias: "201", label: "Origin", node: "air", harness: "codex" },
        { agent: childId, alias: "202", label: "Child", node: "air", harness: "codex", fork_source_agent: sourceId },
      ] as const;

      wrap(
        <LiveChatViewProvider value={{ agents: roster, loading: false }}>
          <AgentSidebar {...handlers} liveAgents={roster} />
        </LiveChatViewProvider>,
      );
      fireEvent.mouseEnter(screen.getByRole("button", { name: "#202 · Child" }));
      act(() => {
        vi.advanceTimersByTime(450);
      });
      const badge = screen.getByTestId("agent-hover-fork-source");
      expect(badge.textContent).toBe("Forked from #201 · Origin");
    } finally {
      vi.useRealTimers();
    }
  });
});
