import { readLiveRosterResult } from "@/lib/transport/host/live-wire";
import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AgentRowPill, ATTENTION_BAR_CLASS } from "@/components/agents/agent-row";

import { BAR_DIVIDER_CLASS } from "@/lib/layout/layout";
import { LiveChatViewProvider } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";

import {
  handlers,
  installMenuPolyfills,
  NARROW_MEDIA,
  resetSidebarTestState,
  state,
  wrap,
} from "./sidebar-test-mock";

// meiva:note
// Every input arrives as a value and no module is replaced: the roster through props, the
// drawer/search selection through the store, and the viewport through the fake browser.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md

import { AgentSidebar } from "./index";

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
  wrap(<AgentSidebar {...handlers} liveAgents={[{ agent, alias: "2697" }]} />);

  const liveRow = screen.getByRole("button", { name: "#2101" });
  fireEvent.click(liveRow);
  expect(useStore.getState().activeId).toBe(2697);
  expect(liveRow.getAttribute("aria-current")).toBe("true");
});

it("routes the Shell, Bot count and Clock to their Inspector sections", () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  const inspect = vi.fn();
  wrap(<AgentSidebar {...handlers} onInspectLiveActivity={inspect} liveAgents={[{
    agent, alias: "405", active_shells_count: 1, active_workers_count: 2,
    active_schedules: [{
      id: 17, external_id: null, source: "platform", name: "Planning", status: "scheduled",
      trigger_kind: "at", cron_expr: null, interval_seconds: null, run_at: null,
      timezone: null, next_launch_at: null,
    }],
  }]} />);

  fireEvent.click(screen.getByRole("button", { name: "1 running shell" }));
  expect(useStore.getState().activeId).toBe(405);
  expect(inspect).toHaveBeenLastCalledWith(agent, "shells");
  const bot = screen.getByRole("button", { name: "2 active descendants" });
  expect(bot.textContent).toBe("2");
  fireEvent.click(bot);
  expect(inspect).toHaveBeenLastCalledWith(agent, "subagents");
  fireEvent.click(screen.getByRole("button", { name: /active schedule/ }));
  expect(inspect).toHaveBeenLastCalledWith(agent, "schedules");
});

it("shows active schedules in a clean Descendants-style hover card without leading row icons", async () => {
  vi.useFakeTimers();
  try {
    const agent = "0190a000-0000-7000-8000-000000000011";
    wrap(
      <AgentSidebar
        {...handlers}
        onInspectLiveActivity={vi.fn()}
        liveAgents={[{
          agent,
          alias: "406",
          active_schedules: [
            {
              id: 17, external_id: null, source: "platform", name: "Daily digest", status: "scheduled",
              trigger_kind: "cron", cron_expr: "0 9 * * *", interval_seconds: null, run_at: null,
              timezone: "UTC", next_launch_at: null,
            },
            {
              id: 18, external_id: null, source: "platform", name: "Health check", status: "error",
              trigger_kind: "every", cron_expr: null, interval_seconds: 300, run_at: null,
              timezone: null, next_launch_at: null,
            },
          ],
        }]}
      />,
    );

    const scheduleButton = screen.getByRole("button", { name: "2 active schedules" });
    expect(scheduleButton.getAttribute("title")).toBeNull();
    fireEvent.mouseEnter(scheduleButton);
    await act(() => vi.advanceTimersByTimeAsync(400));

    const card = screen.getByTestId("schedule-hover-card");
    expect(within(card).getByText("Schedules")).toBeTruthy();
    expect(within(card).getByText("2")).toBeTruthy();
    const list = within(card).getByRole("list");
    expect(list.className).toContain("divide-y");
    expect(list.querySelectorAll("svg")).toHaveLength(0);
    expect(within(list).getByText("Daily digest")).toBeTruthy();
    expect(within(list).getByText("daily")).toBeTruthy();
    expect(within(list).getByText("Health check")).toBeTruthy();
    expect(within(list).getByText("error")).toBeTruthy();

    fireEvent.mouseLeave(scheduleButton);
    expect(screen.queryByTestId("schedule-hover-card")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("shows the working ring on running live sidebar rows and removes it when idle", () => {
  const runningAgent = "0190a000-0000-7000-8000-000000000305";
  const idleAgent = "0190a000-0000-7000-8000-000000000306";
  const { container, rerender } = wrap(
    <AgentSidebar
      {...handlers}

      liveAgents={[
        { agent: runningAgent, alias: "405", label: "Coordinator", status: "running" },
        { agent: idleAgent, alias: "406", label: "Idle worker", status: "idling" },
      ]}
    />,
  );
  const rings = container.querySelectorAll("[data-testid=working-ring]");
  expect(rings).toHaveLength(1);
  expect(rings[0].closest("[data-live-agent-alias]")?.getAttribute("data-live-agent-alias")).toBe("405");

  rerender(
    <AgentSidebar
      {...handlers}

      liveAgents={[
        { agent: runningAgent, alias: "405", label: "Coordinator", status: "idling" },
        { agent: idleAgent, alias: "406", label: "Idle worker", status: "idling" },
      ]}
    />,
  );
  expect(container.querySelectorAll("[data-testid=working-ring]")).toHaveLength(0);
  // Both rows keep their leading slot, so idling moves no title.
  expect(container.querySelectorAll("[data-testid=working-slot]")).toHaveLength(2);
});

it("puts the working slot left of the attention bar and keeps it reserved when idle", () => {
  const agent = "0190a000-0000-7000-8000-000000000407";
  const row = (status: "running" | "idling") => (
    <AgentSidebar
      {...handlers}
      liveAgents={[{
        agent, alias: "407", label: "Unread", status,
        chat_view: { hidden: false, unread: true, seen_seq: "1", manual_unread_revision: null, has_open_question: false },
      }]}
    />
  );
  const { rerender } = wrap(row("running"));
  const slot = screen.getByTestId("working-slot");
  const bar = screen.getByTestId("attention-bar");
  // 18px lie right of the slot (mr-2 + pr-1.5 + the row item's 4px), so the 2.5px bar is centered 8px in.
  expect(slot.nextElementSibling).toBe(bar);
  expect(slot.className).toContain("mr-2");
  expect(bar.className).toContain("absolute right-[8px]");
  const workingSlotClass = slot.className;

  rerender(row("idling"));
  expect(screen.getByTestId("working-slot")).toBe(slot);
  expect(slot.childElementCount).toBe(0);
  expect(slot.className).toBe(workingSlotClass);
  expect(screen.getByTestId("attention-bar")).toBe(bar);
});

it("keeps the attention bar on a read row while a question is open", () => {
  wrap(
    <AgentSidebar
      {...handlers}
      liveAgents={[{
        agent: "0190a000-0000-7000-8000-000000000408", alias: "308", label: "Asking",
        chat_view: { hidden: false, unread: false, seen_seq: "1", manual_unread_revision: null, has_open_question: true },
      }]}
    />,
  );
  expect(screen.getByTestId("attention-bar").getAttribute("aria-label")).toBe("Waiting for your answer");
});

it.each([false, true])("groups authorized agents by parent and sorts each branch newest first (mobile=%s)", (mobile) => {
  const roster = [
    { agent: "0190a000-0000-7000-8000-000000000001", alias: "305", label: "Studio", parent: { agent: "0190a000-0000-7000-8000-000000000002" }, active_workers_count: 1 },
    { agent: "0190a000-0000-7000-8000-000000000002", alias: "211", label: "Parent", active_workers_count: 0 },
    { agent: "0190a000-0000-7000-8000-000000000003", alias: "6101", parent: { agent: "0190a000-0000-7000-8000-000000000002" } },
    { agent: "0190a000-0000-7000-8000-000000000004", alias: "2101", parent: { agent: "0190a000-0000-7000-8000-000000000002" } },
    { agent: "0190a000-0000-7000-8000-000000000005", alias: "47", parent: { agent: "0190a000-0000-7000-8000-000000000012", alias: "12" } },
  ] as const;
  const { container } = wrap(
    <AgentSidebar {...handlers} liveAgents={roster} onInspectLiveActivity={vi.fn()} />,
    mobile ? { media: NARROW_MEDIA, mobileSidebarOpen: true } : {},
  );
  const parent = container.querySelector('li[data-live-agent-alias="228"]');
  const children = [...(parent?.querySelectorAll("[data-live-agent-alias]") ?? [])];
  expect(children.map((element) => element.getAttribute("data-live-agent-alias"))).toEqual(["2697", "6942", "405"]);
  expect(screen.getByRole("button", { name: "#305 · Studio" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "1 active descendant" }).closest("li")?.getAttribute("data-live-agent-alias")).toBe("405");
  expect(screen.queryByText("#12")).toBeNull();
  expect(screen.queryByRole("button", { name: /open inspector for/i })).toBeNull();
  expect(screen.queryByRole("button", { name: /collapse #211/i })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Search agents" }));
  const results = within(screen.getByRole("dialog", { name: "Search agents" }));
  expect(results.getAllByRole("button").map((button) => button.textContent))
    .toEqual(["#47", "#2101", "#6101", "#211 · Parent", "#305 · Studio"]);
  fireEvent.change(results.getByRole("searchbox"), { target: { value: "Studio" } });
  expect(results.queryByRole("button", { name: "#6101" })).toBeNull();
  expect(results.getByRole("button", { name: "#305 · Studio" })).toBeTruthy();
  fireEvent.click(screen.getByTestId("search-overlay-backdrop"));
  fireEvent.click(screen.getByRole("button", { name: "#305 · Studio" }));
  expect(useStore.getState().activeId).toBe(405);
});

it("shows live unread state and can unhide a parent without losing its visible child", async () => {
  const parent = "0190a000-0000-7000-8000-000000000001";
  const roster = [
    {
      agent: parent, alias: "228", capabilities: { set_chat_visibility: true, mark_chat_unread: true },
      chat_view: { hidden: true, unread: true, seen_seq: "0", manual_unread_revision: "1", has_open_question: false },
    },
    {
      agent: "0190a000-0000-7000-8000-000000000002", alias: "305", parent: { agent: parent },
    },
  ] as const;
  const updateView = vi.fn().mockResolvedValue(undefined);
  const { container } = wrap(
    <LiveChatViewProvider value={{ agents: roster, updateView, loading: false }}>
      <AgentSidebar {...handlers} liveAgents={roster} />
    </LiveChatViewProvider>,
  );

  expect(screen.queryByRole("button", { name: "#211" })).toBeNull();
  expect(screen.getByRole("button", { name: "#305" })).toBeTruthy();
  act(() => useStore.getState().setShowHiddenLiveAgents(true));
  const parentRow = container.querySelector('li[data-live-agent-alias="228"]');
  if (!parentRow) throw new Error("Missing hidden conversation row.");
  expect(within(parentRow as HTMLElement).getByRole("button", { name: "#305" })).toBeTruthy();
  expect(within(parentRow as HTMLElement).getByRole("img", { name: "Marked as unread" })).toBeTruthy();
  fireEvent.contextMenu(screen.getByRole("button", { name: "#211" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Unhide" }));
  expect(updateView).toHaveBeenCalledWith(parent, { action: "set_chat_visibility", hidden: false });
});

it("skips multiple hidden roster rows and restores their branches when shown", () => {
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
  act(() => useStore.getState().setShowHiddenLiveAgents(true));
  expect(parentOfChild()).toBe(screen.getByRole("button", { name: "#3" }).closest("li"));
});

it("dispatches sidebar actions while still rendering the supplied roster snapshot", async () => {
  const agent = "0190a000-0000-7000-8000-000000002101" as const;
  const pending = new Promise<void>(() => undefined);
  const updateView = vi.fn().mockReturnValue(pending);
  const roster = [{
    agent,
    alias: "2697",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: "19", has_open_question: false },
    capabilities: { set_chat_visibility: true, mark_chat_unread: true, clear_chat_unread: true },
  }] as const;

  wrap(
    <LiveChatViewProvider value={{ agents: roster, updateView, loading: false }}>
      <AgentSidebar {...handlers} liveAgents={roster} />
    </LiveChatViewProvider>,
    { activeId: 2697 },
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

it("triggers clear_chat_unread immediately when clicking an unselected manually unread row while visible", () => {
  const agent = "0190a000-0000-7000-8000-000000002103" as const;
  const updateView = vi.fn().mockResolvedValue(undefined);
  const roster = [{
    agent,
    alias: "2699",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: "21", has_open_question: false },
    capabilities: { clear_chat_unread: true },
  }] as const;

  wrap(
    <LiveChatViewProvider value={{ agents: roster, updateView, loading: false }}>
      <AgentSidebar {...handlers} liveAgents={roster} />
    </LiveChatViewProvider>,
    { activeId: null },
  );

  fireEvent.click(screen.getByRole("button", { name: "#2103" }));
  expect(useStore.getState().activeId).toBe(2699);
  expect(updateView).toHaveBeenCalledWith(agent, {
    action: "clear_chat_unread",
    observed_revision: "21",
  });
});

it("does not clear unread when clicking a row while the document is hidden", () => {
  const agent = "0190a000-0000-7000-8000-000000002104" as const;
  const updateView = vi.fn().mockResolvedValue(undefined);
  const beginReading = vi.fn();
  const roster = [{
    agent,
    alias: "2700",
    chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: "22", has_open_question: false },
    capabilities: { clear_chat_unread: true, advance_chat_seen: true },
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

it("counts only active hidden subagents in live sidebar fallback badge to match Inspector", () => {
  const agent = "0190a000-0000-7000-8000-000000002102" as const;
  const inspect = vi.fn();
  wrap(
    <AgentSidebar
      {...handlers}

      onInspectLiveActivity={inspect}
      liveAgents={[{
        agent,
        alias: "2698",
        subagents: [
          {
            source: "harness", agent: null, external_id: "active-1", alias: null,
            label: "Active task", status: "running", harness: "antigravity", node: "mini",
            model: null, started_at: null, last_active_at: null, display_to_user: false,
            active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
          },
          {
            source: "harness", agent: null, external_id: "idle-1", alias: null,
            label: "Finished task", status: "idling", harness: "antigravity", node: "mini",
            model: null, started_at: null, last_active_at: null, display_to_user: false,
            active_shells_count: 0, active_schedules_count: 0, active_workers_count: 0,
          },
        ],
      }]}
    />,
  );

  const bot = screen.getByRole("button", { name: "1 active descendant" });
  expect(bot.textContent).toBe("1");
});

it("renders hosted and external roster rows, skipping a malformed row", async () => {
  vi.useFakeTimers();
  try {
    const externalUuid = "0190a000-0000-7000-8000-000000009001";
    const clusterUuid = "0190a000-0000-7000-8000-000000000305";
    const roster = [
      {
        agent: externalUuid,
        alias: "9001",
        label: "Duet Lead",
        kind: "external",
        harness: "external_mcp",
        node: "mac-mini",
        status: "idling",
        capabilities: { submit: true, stop: false },
        last_seen_at: "2026-12-15T08:00:00Z",
        chat_view: { hidden: false, unread: true, seen_seq: "0", manual_unread_revision: null, has_open_question: false },
      },
      {
        agent: clusterUuid,
        alias: "405",
        label: "Cluster Agy",
        kind: "cluster",
        harness: "antigravity",
        node: "mac-mini",
        status: "idling",
        capabilities: { submit: true, stop: true },
      },
    ] as const;

    const { agents } = readLiveRosterResult({ agents: roster, unavailable_hosts: [] });
    const { container } = wrap(<AgentSidebar {...handlers} liveAgents={agents} />);
    const extRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="9001"]')!;
    const clusterRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="405"]')!;

    expect(within(extRow).queryByTestId("external-agent-badge")).toBeNull();
    expect(within(extRow).queryByTestId("unread-count-badge")).toBeNull();
    expect(within(extRow).getByRole("img", { name: "Unread message" })).toBeTruthy();
    expect(within(extRow).getByTestId("attention-bar")).toBeTruthy();

    expect(within(clusterRow).queryByTestId("external-agent-badge")).toBeNull();
    expect(within(clusterRow).queryByTestId("unread-count-badge")).toBeNull();

    fireEvent.mouseEnter(within(extRow).getByRole("button", { name: "#9001 · Duet Lead" }));
    await act(() => vi.advanceTimersByTimeAsync(399));
    expect(screen.queryByRole("tooltip")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(1));
    const card = screen.getByRole("tooltip");
    expect(card.textContent).toContain("Idle");
    expect(card.textContent).not.toContain("Online");
    expect(card.textContent).toContain("External MCP");
    expect(card.textContent).toContain("mac-mini");
    expect(card.textContent).toContain("Unread message");

    fireEvent.click(screen.getByRole("button", { name: "Search agents" }));
    const dialog = within(screen.getByRole("dialog", { name: "Search agents" }));
    expect(dialog.getByRole("button", { name: "#9001 · Duet Lead" })).toBeTruthy();
    expect(dialog.queryByTestId("external-agent-badge")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("shows Active without WorkingRing when active && !working, Unavailable or the last contact separately, and hidden-only Bot badge", async () => {
  vi.useFakeTimers();
  try {
    const activeWaiting = "0190a000-0000-7000-8000-000000000501";
    const visibleOnly = "0190a000-0000-7000-8000-000000000502";
    const unreachable = "0190a000-0000-7000-8000-000000000503";
    const cloud = "0190a000-0000-7000-8000-000000000504";
    const { container } = wrap(
      <AgentSidebar
        {...handlers}
        onInspectLiveActivity={vi.fn()}
        liveAgents={[
          {
            agent: activeWaiting,
            alias: "501",
            label: "Waiting Lead",
            harness: "codex",
            node: "mac-mini",
            status: "idling",
            working: false,
            active: true,
            liveness: "active",
            active_descendants_count: 4,
            active_hidden_descendants_count: 1,
            active_workers_count: 1,
          },
          {
            agent: visibleOnly,
            alias: "502",
            label: "Visible Parent",
            harness: "codex",
            node: "mac-mini",
            status: "idling",
            working: false,
            active: true,
            liveness: "active",
            active_descendants_count: 3,
            active_hidden_descendants_count: 0,
            active_workers_count: 3,
          },
          {
            agent: unreachable,
            alias: "503",
            label: "Offline Host",
            harness: "codex",
            node: "air",
            status: "idling",
            working: false,
            active: false,
            liveness: "unavailable",
          },
          {
            agent: cloud,
            alias: "504",
            label: "Cloud Duet",
            harness: "claude_duet",
            node: "mac-mini",
            status: "idling",
            working: false,
            active: false,
            liveness: "unavailable",
            last_seen_at: "2026-05-19T23:55:00Z",
          },
        ]}
      />,
    );

    expect(container.querySelectorAll("[data-testid=working-ring]")).toHaveLength(0);
    const waitingRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="501"]')!;
    const bot = within(waitingRow).getByRole("button", { name: "1 active descendant" });
    expect(bot.textContent).toBe("1");
    const visibleOnlyRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="502"]')!;
    expect(within(visibleOnlyRow).queryByRole("button", { name: /active descendant/ })).toBeNull();

    fireEvent.mouseEnter(within(waitingRow).getByRole("button", { name: "#501 · Waiting Lead" }));
    await act(() => vi.advanceTimersByTimeAsync(400));
    expect(screen.getByRole("tooltip").textContent).toContain("Active");
    expect(screen.getByRole("tooltip").textContent).not.toContain("Working");
    expect(screen.getByRole("tooltip").textContent).not.toContain("Online");
    fireEvent.mouseLeave(within(waitingRow).getByRole("button", { name: "#501 · Waiting Lead" }));

    const offlineRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="503"]')!;
    fireEvent.mouseEnter(within(offlineRow).getByRole("button", { name: "#503 · Offline Host" }));
    await act(() => vi.advanceTimersByTimeAsync(400));
    expect(screen.getByRole("tooltip").textContent).toContain("Unavailable");
    fireEvent.mouseLeave(within(offlineRow).getByRole("button", { name: "#503 · Offline Host" }));

    const cloudRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="504"]')!;
    fireEvent.mouseEnter(within(cloudRow).getByRole("button", { name: "#504 · Cloud Duet" }));
    await act(() => vi.advanceTimersByTimeAsync(400));
    expect(screen.getByRole("tooltip").textContent).toContain("Last contact 5m ago");
    expect(screen.getByRole("tooltip").textContent).not.toContain("Unavailable");
  } finally {
    vi.useRealTimers();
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

const ROW = [{ agent: "0190a000-0000-7000-8000-000000000011", alias: "11" }] as const;

describe("DesktopSidebar", () => {
  it("leaves the vertical separator to the owning layout handle", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    expect(screen.getByText("Meiva").closest("aside")?.className).not.toContain("border-r");
  });

  it("insets the expanded title divider", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    const header = screen.getByText("Meiva").closest("header");
    for (const dividerClass of BAR_DIVIDER_CLASS.split(" ")) {
      expect(header?.className).toContain(dividerClass);
    }
    expect(header?.classList.contains("relative")).toBe(true);
    expect(header?.className).not.toContain("border-b");
  });

  it("aside clips horizontal overflow (overflow-x-hidden backstop)", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    const aside = screen.getByText("Meiva").closest("aside");
    expect(aside?.className).toContain("overflow-x-hidden");
  });

  it("aside is a flex column (without display:flex the agent-list ScrollArea stops bounding and the whole aside — header/bars/fixed footer — scrolls together)", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    const aside = screen.getByText("Meiva").closest("aside");
    expect(aside?.className).toContain("flex");
    expect(aside?.className).toContain("flex-col");
  });

  it("fills the resizable panel frame", () => {
    const { container } = wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    const aside = container.querySelector<HTMLElement>("aside")!;
    expect(aside).toBeTruthy();
    expect(aside.className).toContain("w-full");
    expect(aside.style.width).toBe("");
  });

  it("uses the shared bar height without vertical padding and scales the wordmark", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    const header = screen.getByText("Meiva").closest("header")!;
    expect(header.classList).toContain("h-9");
    expect(header.classList).not.toContain("py-2");
    const logo = header.querySelector("h1 svg")!;
    expect(logo.classList).toContain("h-[18px]");
  });

  it("attaches the sidebar header to the native title bar and detaches on unmount", () => {
    const hostWindow = window as unknown as { __MEIVA_APP__?: { attachTitlebar?: (header: HTMLElement) => () => void } };
    const detach = vi.fn();
    const attachTitlebar = vi.fn(() => detach);
    hostWindow.__MEIVA_APP__ = { attachTitlebar };
    try {
      const { unmount } = wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
      const header = screen.getByText("Meiva").closest("header")!;
      expect(attachTitlebar).toHaveBeenCalledWith(header);
      expect(header.hasAttribute("data-window-sidebar-header")).toBe(true);
      unmount();
      expect(detach).toHaveBeenCalledTimes(1);
    } finally {
      delete hostWindow.__MEIVA_APP__;
    }
  });
});

describe("MobileSidebar open/close", () => {
  beforeEach(() => {
    state.media = NARROW_MEDIA;
  });

  it("mobileOpen=false → not rendered (null)", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={ROW} />);
    expect(screen.queryByLabelText("Close sidebar")).toBeNull();
  });

  it("mobileOpen=true → renders overlay + close button", () => {
    state.mobileSidebarOpen = true;
    wrap(<AgentSidebar {...handlers} liveAgents={ROW} />);
    expect(screen.getByLabelText("Close sidebar")).toBeTruthy();
  });

  it("click close X → setMobileSidebarOpen(false)", () => {
    state.mobileSidebarOpen = true;
    wrap(<AgentSidebar {...handlers} liveAgents={ROW} />);
    fireEvent.click(screen.getByLabelText("Close sidebar"));
    expect(useStore.getState().mobileSidebarOpen).toBe(false);
  });

  it("drawer renders the roster and closes after a row is picked", () => {
    state.mobileSidebarOpen = true;
    wrap(<AgentSidebar {...handlers} liveAgents={ROW} />);
    expect(screen.getByRole("button", { name: "Search agents" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "#11" }));
    expect(useStore.getState().activeId).toBe(11);
    expect(useStore.getState().mobileSidebarOpen).toBe(false);
  });
});

describe("SidebarBody empty / loading", () => {
  it("empty roster → the body says so and renders no list items", async () => {
    wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    expect(await screen.findByText(/No visible agents/)).toBeTruthy();
    expect(screen.queryAllByRole("listitem")).toHaveLength(0);
  });

  it("roster still loading with no rows → one spinner", () => {
    state.isLoading = true;
    const { container } = wrap(<AgentSidebar {...handlers} liveAgents={[]} />);
    expect(screen.getByRole("status", { name: "Loading agents…" })).toBeTruthy();
    expect(screen.queryByText("Loading agents…")).toBeNull();
    expect(container.querySelectorAll(".animate-pulse")).toHaveLength(0);
  });
});

describe("Sidebar compactness and hover model/effort formatting", () => {
  it("uses tight horizontal inset on the agent list and row pill", () => {
    const { container } = wrap(
      <AgentSidebar
        {...handlers}
        liveAgents={[{ agent: "0190a000-0000-7000-8000-000000000071", alias: "71", label: "Compact" }]}
      />,
    );
    const list = container.querySelector("ul")!;
    expect(list.className).not.toContain("px-1.5");
    const pill = container.querySelector<HTMLElement>(".agent-row-pill")!;
    expect(pill.className).toContain("pr-1.5");
    expect(container.querySelector<HTMLElement>('[data-testid="working-slot"]')?.className).toContain("mr-2");
    const markup = renderToStaticMarkup(<AgentRowPill depth={0} active={false}><span>x</span></AgentRowPill>);
    expect(markup).toContain("padding-left:min(6px, 30%)");
    expect(ATTENTION_BAR_CLASS).toContain("right-[8px]");
  });

  it("renders model and effort values without redundant labels and handles absent fields", async () => {
    vi.useFakeTimers();
    try {
      const bothUuid = "0190a000-0000-7000-8000-000000000081";
      const modelOnlyUuid = "0190a000-0000-7000-8000-000000000082";
      const effortOnlyUuid = "0190a000-0000-7000-8000-000000000083";
      const noneUuid = "0190a000-0000-7000-8000-000000000084";
      wrap(
        <AgentSidebar
          {...handlers}
          liveAgents={[
            { agent: bothUuid, alias: "81", label: "Both", llm_model: "gemini-4-neon", reasoning_effort: "high" },
            { agent: modelOnlyUuid, alias: "82", label: "Model only", llm_model: "gemini-4-neon" },
            { agent: effortOnlyUuid, alias: "83", label: "Effort only", reasoning_effort: "xhigh" },
            { agent: noneUuid, alias: "84", label: "Neither" },
          ]}
        />,
      );

      const bothBtn = screen.getByRole("button", { name: "#81 · Both" });
      fireEvent.mouseEnter(bothBtn);
      await act(() => vi.advanceTimersByTimeAsync(400));
      let card = within(screen.getByRole("tooltip"));
      expect(card.getByTestId("agent-hover-model").textContent).toBe("Gemini 4 Neon");
      expect(card.getByTestId("agent-hover-effort").textContent).toBe("High");
      expect(card.queryByText("Model")).toBeNull();
      expect(card.queryByText("Effort")).toBeNull();
      fireEvent.mouseLeave(bothBtn);

      const modelOnlyBtn = screen.getByRole("button", { name: "#82 · Model only" });
      fireEvent.mouseEnter(modelOnlyBtn);
      card = within(screen.getByRole("tooltip"));
      expect(card.getByTestId("agent-hover-model").textContent).toBe("Gemini 4 Neon");
      expect(card.queryByTestId("agent-hover-effort")).toBeNull();
      expect(card.queryByText("·")).toBeNull();
      fireEvent.mouseLeave(modelOnlyBtn);

      const effortOnlyBtn = screen.getByRole("button", { name: "#83 · Effort only" });
      fireEvent.mouseEnter(effortOnlyBtn);
      card = within(screen.getByRole("tooltip"));
      expect(card.queryByTestId("agent-hover-model")).toBeNull();
      expect(card.getByTestId("agent-hover-effort").textContent).toBe("Extra High");
      expect(card.queryByText("·")).toBeNull();
      fireEvent.mouseLeave(effortOnlyBtn);

      const noneBtn = screen.getByRole("button", { name: "#84 · Neither" });
      fireEvent.mouseEnter(noneBtn);
      card = within(screen.getByRole("tooltip"));
      expect(card.queryByTestId("agent-hover-model")).toBeNull();
      expect(card.queryByTestId("agent-hover-effort")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Inline agent rename", () => {
  it("opens from context menu even without view capabilities, uses a borderless zero-box input, and commits once on Enter", async () => {
    const agent = "0190a000-0000-7000-8000-000000000091" as const;
    const setLabel = vi.fn().mockResolvedValue(undefined);
    const roster = [{ agent, alias: "91", label: "Studio" }] as const;

    const { container } = wrap(
      <LiveChatViewProvider value={{ agents: roster, setLabel, loading: false }}>
        <AgentSidebar {...handlers} liveAgents={roster} />
      </LiveChatViewProvider>,
    );

    fireEvent.contextMenu(screen.getByRole("button", { name: "#91 · Studio" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));

    const input = await screen.findByRole<HTMLInputElement>("textbox", { name: "Rename agent" });
    expect(input.value).toBe("Studio");
    expect(container.querySelector(".agent-row-pill-editing")).toBeTruthy();
    expect(input.className).toContain("border-0");
    expect(input.className).toContain("bg-transparent");
    expect(input.className).toContain("p-0");
    expect(input.className).toContain("m-0");
    expect(input.className).toContain("outline-none");
    expect(input.className).toContain("ring-0");
    expect(input.className).toContain("h-4");
    expect(input.className).toContain("[font:inherit]");
    expect(input.className).toContain("[line-height:inherit]");
    expect(input.getAttribute("autocorrect")).toBe("off");
    expect(input.getAttribute("autocapitalize")).toBe("none");
    expect(input.getAttribute("spellcheck")).toBe("false");
    // Immutable alias prefix stays in place beside the input.
    expect(input.previousElementSibling?.textContent).toBe("#91 · ");

    // Focus moves into the input after Radix closes the context menu.
    await act(async () => {
      await new Promise((resolve) => requestAnimationFrame(resolve));
    });
    expect(document.activeElement).toBe(input);

    fireEvent.change(input, { target: { value: "  Lead Architect  " } });
    // IME composition ignores Enter and Escape.
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    fireEvent.keyDown(input, { key: "Escape", isComposing: true });
    expect(setLabel).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.blur(input);
    expect(setLabel).toHaveBeenCalledTimes(1);
    expect(setLabel).toHaveBeenCalledWith(agent, "Lead Architect");
    expect(screen.queryByRole("textbox", { name: "Rename agent" })).toBeNull();
  });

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
