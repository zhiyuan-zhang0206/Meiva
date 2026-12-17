import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { BAR_DIVIDER_CLASS } from "@/lib/layout/layout";
import { LiveChatViewProvider } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";
import { transport } from "@/test-support/fake-api";

import {
  handlers,
  installMenuPolyfills,
  makeAgent,
  NARROW_MEDIA,
  openRowMenu,
  queryRow,
  resetSidebarTestState,
  rowButton,
  rowItem,
  state,
  treeGuideDepths,
  wrap,
} from "./sidebar-test-mock";

// meiva:note
// Every input arrives as a value and no module is replaced: the roster through props, preferences
// through the settings cache, the drawer/search selection through the store, the viewport through
// the fake browser, and the route change through the navigation value the harness hands in.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md

import { AgentSidebar } from "./index";

beforeAll(installMenuPolyfills);
afterEach(cleanup);
beforeEach(resetSidebarTestState);

it("selects an authorized live row by UUID without a legacy row mutation", () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  wrap(<AgentSidebar {...handlers} agents={[makeAgent({ agent_id: 12 })]} liveAgents={[{ agent, label: "Live test agent" }]} />);

  const liveRow = screen.getByRole("button", { name: "Live test agent" });
  fireEvent.click(liveRow);
  expect(useStore.getState().activeId).toBe(agent);
  expect(liveRow.getAttribute("aria-current")).toBe("true");
  expect(transport.writePublicationReadState).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "#12" }));
  expect(useStore.getState().activeId).toBe(12);
  expect(liveRow.hasAttribute("aria-current")).toBe(false);
});

it("keeps the signed numeric bookmark when selecting a live-only sidebar row", () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  wrap(<AgentSidebar {...handlers} agents={[]} liveAgents={[{ agent, alias: "2697" }]} />);

  const liveRow = screen.getByRole("button", { name: "#2697" });
  fireEvent.click(liveRow);
  expect(useStore.getState().activeId).toBe(2697);
  expect(liveRow.getAttribute("aria-current")).toBe("true");
  expect(transport.writePublicationReadState).not.toHaveBeenCalled();
});

it("routes the Shell, Bot count and Clock to their Inspector sections", () => {
  const agent = "0190a000-0000-7000-8000-000000000001";
  const inspect = vi.fn();
  wrap(<AgentSidebar {...handlers} agents={[]} onInspectLiveActivity={inspect} liveAgents={[{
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
  const bot = screen.getByRole("button", { name: "2 active sub-agents" });
  expect(bot.textContent).toBe("2");
  fireEvent.click(bot);
  expect(inspect).toHaveBeenLastCalledWith(agent, "subagents");
  fireEvent.click(screen.getByRole("button", { name: /active schedule/ }));
  expect(inspect).toHaveBeenLastCalledWith(agent, "schedules");
});

it("shows the working ring on running live sidebar rows and removes it when idle", () => {
  const runningAgent = "0190a000-0000-7000-8000-000000000405";
  const idleAgent = "0190a000-0000-7000-8000-000000000406";
  const { container, rerender } = wrap(
    <AgentSidebar
      {...handlers}
      agents={[]}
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
      agents={[]}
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

it.each([false, true])("groups authorized agents by parent and sorts each branch numerically (mobile=%s)", (mobile) => {
  const roster = [
    { agent: "0190a000-0000-7000-8000-000000000001", alias: "405", label: "Studio", parent_alias: "228", active_workers_count: 1 },
    { agent: "0190a000-0000-7000-8000-000000000002", alias: "228", label: "Parent", active_workers_count: 0 },
    { agent: "0190a000-0000-7000-8000-000000000003", alias: "6942", parent_alias: "228" },
    { agent: "0190a000-0000-7000-8000-000000000004", alias: "2697", parent_alias: "228" },
    { agent: "0190a000-0000-7000-8000-000000000005", alias: "47", parent_alias: "12", ancestors: [{ alias: "12" }] },
  ] as const;
  const { container } = wrap(
    <AgentSidebar {...handlers} agents={[]} liveAgents={roster} onInspectLiveActivity={vi.fn()} />,
    {},
    mobile ? { media: NARROW_MEDIA, mobileSidebarOpen: true } : {},
  );
  const parent = container.querySelector('li[data-live-agent-alias="228"]');
  const children = [...(parent?.querySelectorAll("[data-live-agent-alias]") ?? [])];
  expect(children.map((element) => element.getAttribute("data-live-agent-alias"))).toEqual(["6942", "2697", "405"]);
  expect(screen.getByRole("button", { name: "#405 · Studio" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "1 active sub-agent" }).closest("li")?.getAttribute("data-live-agent-alias")).toBe("405");
  expect(screen.queryByRole("button", { name: "#12" })).toBeNull();
  expect(screen.queryByRole("button", { name: /open inspector for/i })).toBeNull();
  expect(screen.queryByRole("button", { name: /collapse #228/i })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Search agents" }));
  const results = within(screen.getByRole("dialog", { name: "Search agents" }));
  expect(results.getAllByRole("button").map((button) => button.textContent))
    .toEqual(["#6942", "#2697", "#405 · Studio", "#228 · Parent", "#47"]);
  fireEvent.change(results.getByRole("searchbox"), { target: { value: "Studio" } });
  expect(results.queryByRole("button", { name: "#6942" })).toBeNull();
  expect(results.getByRole("button", { name: "#405 · Studio" })).toBeTruthy();
  fireEvent.click(screen.getByTestId("search-overlay-backdrop"));
  fireEvent.click(screen.getByRole("button", { name: "#405 · Studio" }));
  expect(useStore.getState().activeId).toBe(405);
  expect(transport.listAgents).not.toHaveBeenCalled();
});

it("shows live unread state and can unhide a parent without losing its visible child", async () => {
  const parent = "0190a000-0000-7000-8000-000000000001";
  const roster = [
    {
      agent: parent, alias: "228", capabilities: { set_chat_visibility: true, mark_chat_unread: true },
      chat_view: { hidden: true, unread: true, seen_id: "0", manual_unread_revision: "1" },
    },
    {
      agent: "0190a000-0000-7000-8000-000000000002", alias: "405", parent_alias: "228",
    },
  ] as const;
  const updateView = vi.fn().mockResolvedValue(undefined);
  const { container } = wrap(
    <LiveChatViewProvider value={{ agents: roster, updateView, loading: false }}>
      <AgentSidebar {...handlers} agents={[]} liveAgents={roster} />
    </LiveChatViewProvider>,
  );

  expect(screen.queryByRole("button", { name: "#228" })).toBeNull();
  expect(screen.getByRole("button", { name: "#405" })).toBeTruthy();
  act(() => useStore.getState().setShowHiddenLiveAgents(true));
  const parentRow = container.querySelector('li[data-live-agent-alias="228"]');
  if (!parentRow) throw new Error("Missing hidden conversation row.");
  expect(within(parentRow as HTMLElement).getByRole("button", { name: "#405" })).toBeTruthy();
  expect(within(parentRow as HTMLElement).getByRole("img", { name: "Marked as unread" })).toBeTruthy();
  fireEvent.contextMenu(screen.getByRole("button", { name: "#228" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Unhide" }));
  expect(updateView).toHaveBeenCalledWith(parent, { action: "set_chat_visibility", hidden: false });
});

it("allows immediate repeated optimistic context-menu actions and clears manual unread when clicking an already-selected live row", async () => {
  const agent = "0190a000-0000-7000-8000-000000002697" as const;
  const pending = new Promise<void>(() => undefined);
  const updateView = vi.fn().mockReturnValue(pending);
  const roster = [{
    agent,
    alias: "2697",
    chat_view: { hidden: false, unread: true, seen_id: "0", manual_unread_revision: "19" },
    capabilities: { set_chat_visibility: true, mark_chat_unread: true, clear_chat_unread: true },
  }] as const;

  wrap(
    <LiveChatViewProvider value={{ agents: roster, updateView, loading: false }}>
      <AgentSidebar {...handlers} agents={[]} liveAgents={roster} />
    </LiveChatViewProvider>,
    {},
    { activeId: 2697 },
  );

  // Clicking an already-selected manually-unread live row immediately clears manual unread.
  fireEvent.click(screen.getByRole("button", { name: "#2697" }));
  expect(updateView).toHaveBeenNthCalledWith(1, agent, {
    action: "clear_chat_unread",
    observed_revision: "19",
  });

  // Even while the first request is still pending, context-menu actions remain enabled and dispatch immediately.
  fireEvent.contextMenu(screen.getByRole("button", { name: "#2697" }));
  const markUnread = await screen.findByRole("menuitem", { name: "Mark as unread" });
  expect(markUnread.getAttribute("aria-disabled")).toBeNull();
  fireEvent.click(markUnread);
  expect(updateView).toHaveBeenNthCalledWith(2, agent, { action: "mark_chat_unread" });

  fireEvent.contextMenu(screen.getByRole("button", { name: "#2697" }));
  const hide = await screen.findByRole("menuitem", { name: "Hide" });
  expect(hide.getAttribute("aria-disabled")).toBeNull();
  fireEvent.click(hide);
  expect(updateView).toHaveBeenNthCalledWith(3, agent, { action: "set_chat_visibility", hidden: true });
});

it("counts only active hidden subagents in live sidebar fallback badge to match Inspector", () => {
  const agent = "0190a000-0000-7000-8000-000000002698" as const;
  const inspect = vi.fn();
  wrap(
    <AgentSidebar
      {...handlers}
      agents={[]}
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

  const bot = screen.getByRole("button", { name: "1 active sub-agent" });
  expect(bot.textContent).toBe("1");
});

it("omits External badge while rendering unread bar, search row, and hover metadata for external agents", async () => {
  vi.useFakeTimers();
  try {
    const externalUuid = "0190a000-0000-7000-8000-000000009001";
    const clusterUuid = "0190a000-0000-7000-8000-000000000405";
    const roster = [
      {
        agent: externalUuid,
        alias: "9001",
        label: "Duet Lead",
        kind: "external",
        harness: "claude_duet",
        node: "mac-mini",
        status: "online",
        client_name: "Claude Duet",
        last_seen_at: "2026-12-15T08:00:00Z",
        chat_view: { hidden: false, unread: true, seen_id: "0", manual_unread_revision: null },
      },
      {
        agent: clusterUuid,
        alias: "405",
        label: "Cluster Agy",
        kind: "cluster",
        harness: "antigravity",
        node: "mac-mini",
        status: "idling",
      },
    ] as const;

    const { container } = wrap(<AgentSidebar {...handlers} agents={[]} liveAgents={roster} />);
    const extRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="9001"]')!;
    const clusterRow = container.querySelector<HTMLElement>('li[data-live-agent-alias="405"]')!;

    expect(within(extRow).queryByTestId("external-agent-badge")).toBeNull();
    expect(within(extRow).queryByTestId("unread-count-badge")).toBeNull();
    expect(within(extRow).getByRole("img", { name: "Unread update from the agent" })).toBeTruthy();
    expect(within(extRow).getByTestId("attention-bar")).toBeTruthy();

    expect(within(clusterRow).queryByTestId("external-agent-badge")).toBeNull();
    expect(within(clusterRow).queryByTestId("unread-count-badge")).toBeNull();

    fireEvent.mouseEnter(within(extRow).getByRole("button", { name: "#9001 · Duet Lead" }));
    await act(() => vi.advanceTimersByTimeAsync(500));
    const card = screen.getByTestId("agent-hover-card");
    expect(card.textContent).not.toContain("External");
    expect(card.textContent).toContain("Online");
    expect(card.textContent).toContain("Claude Duet");
    expect(card.textContent).toContain("mac-mini");
    expect(card.textContent).toContain("Unread update from the agent");

    fireEvent.click(screen.getByRole("button", { name: "Search agents" }));
    const dialog = within(screen.getByRole("dialog", { name: "Search agents" }));
    expect(dialog.getByRole("button", { name: "#9001 · Duet Lead" })).toBeTruthy();
    expect(dialog.queryByTestId("external-agent-badge")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("renders distinct agents sharing an alias side by side and avoids ambiguous parent attachments", () => {
  const firstUuid = "0190a000-0000-7000-8000-000000000101";
  const secondUuid = "0190a000-0000-7000-8000-000000000102";
  const childUuid = "0190a000-0000-7000-8000-000000000103";
  const grandparentUuid = "0190a000-0000-7000-8000-000000000199";
  const fallbackChildUuid = "0190a000-0000-7000-8000-000000000104";
  const roster = [
    { agent: firstUuid, alias: "1", label: "Cluster Lead" },
    { agent: secondUuid, alias: "1", label: "External Duet", kind: "external", harness: "claude_duet" },
    { agent: childUuid, alias: "2", label: "Child of ambiguous", parent_alias: "1" },
    { agent: grandparentUuid, alias: "99", label: "Grandparent" },
    {
      agent: fallbackChildUuid,
      alias: "3",
      label: "Child via ancestor",
      parent_alias: "1",
      ancestors: [{ alias: "1" }, { alias: "99", label: "Grandparent" }],
    },
  ] as const;

  const { container } = wrap(<AgentSidebar {...handlers} agents={[]} liveAgents={roster} />);
  const rows = container.querySelectorAll('li[data-live-agent-alias="1"]');
  expect(rows).toHaveLength(2);
  expect(screen.getByRole("button", { name: "#1 · Cluster Lead" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "#1 · External Duet" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "#2 · Child of ambiguous" })).toBeTruthy();
  for (const row of rows) {
    expect(within(row as HTMLElement).queryByRole("button", { name: "#2 · Child of ambiguous" })).toBeNull();
    expect(within(row as HTMLElement).queryByRole("button", { name: "#3 · Child via ancestor" })).toBeNull();
  }
  const grandparentRow = container.querySelector('li[data-live-agent-alias="99"]');
  expect(within(grandparentRow as HTMLElement).getByRole("button", { name: "#3 · Child via ancestor" })).toBeTruthy();
});

describe("DesktopSidebar collapse/expand", () => {
  it("collapsed=true → the sidebar renders nothing at all", () => {
    state.sidebarCollapsed = true;
    state.pendingSpawnCount = 1;
    state.agents = [
      makeAgent({ agent_id: 1, status: "idling" }),
      makeAgent({ agent_id: 2, status: "running" }),
    ];
    const { container } = wrap(<AgentSidebar {...handlers} />);
    expect(container.querySelector("aside")).toBeNull();
    expect(screen.queryByLabelText("Expand sidebar")).toBeNull();
    expect(screen.queryByText("#1")).toBeNull();
    expect(screen.queryByRole("button", { name: "Create" })).toBeNull();
    expect(container.querySelectorAll(".animate-spin").length).toBe(0);
    expect(container.querySelectorAll(".animate-pulse").length).toBe(0);
  });

  it("collapsed=false → the collapse control sits on the sidebar's own edge", async () => {
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.getByText("Meiva")).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Hide sidebar"));
    await waitFor(() =>
      expect(transport.putSetting).toHaveBeenCalledWith("display.sidebar_collapsed", true),
    );
    expect(screen.queryByLabelText("Drag to resize width")).toBeNull();
  });

  it("leaves the vertical separator to the owning layout handle", () => {
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.getByText("Meiva").closest("aside")?.className).not.toContain("border-r");
  });

  it("insets the expanded title divider", () => {
    wrap(<AgentSidebar {...handlers} />);
    const header = screen.getByText("Meiva").closest("header");
    for (const dividerClass of BAR_DIVIDER_CLASS.split(" ")) {
      expect(header?.className).toContain(dividerClass);
    }
    expect(header?.classList.contains("relative")).toBe(true);
    expect(header?.className).not.toContain("border-b");
  });

  it("expanded sidebar aside clips horizontal overflow (overflow-x-hidden backstop)", () => {
    wrap(<AgentSidebar {...handlers} />);
    const aside = screen.getByText("Meiva").closest("aside");
    expect(aside?.className).toContain("overflow-x-hidden");
  });

  it("expanded sidebar aside is a flex column (Task #1053 regression: R4-PR3 dropped display:flex, so the agent-list ScrollArea stopped bounding and the whole aside — header/bars/fixed footer — scrolled together)", () => {
    wrap(<AgentSidebar {...handlers} />);
    const aside = screen.getByText("Meiva").closest("aside");
    expect(aside?.className).toContain("flex");
    expect(aside?.className).toContain("flex-col");
  });

  it("header + opens the real create form, and its Spawn button calls onSpawn", async () => {
    wrap(<AgentSidebar {...handlers} />);
    expect(transport.getSystemStatus).toHaveBeenCalled();
    expect(transport.refreshHarnessAvailability).not.toHaveBeenCalled();
    // meiva:note
    // Two steps on purpose: the + only reveals the form (machine / model /
    // effort / harness), and the form's own Spawn button is what spawns.
    // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
    fireEvent.click(screen.getByTestId("sidebar-create"));
    const spawn = screen.getByRole<HTMLButtonElement>("button", { name: "Create" });
    await waitFor(() => expect(spawn.disabled).toBe(false));
    fireEvent.click(spawn);
    await waitFor(() => expect(handlers.onSpawn).toHaveBeenCalled());
  });

  it("expanded desktop sidebar fills the resizable panel frame", () => {
    const { container } = wrap(<AgentSidebar {...handlers} />);
    const aside = container.querySelector<HTMLElement>("aside")!;
    expect(aside).toBeTruthy();
    expect(aside.className).toContain("w-full");
    expect(aside.style.width).toBe("");
  });

  it("attaches the sidebar header to the native title bar and detaches on unmount", () => {
    const hostWindow = window as unknown as { __MEIVA_APP__?: { attachTitlebar?: (header: HTMLElement) => () => void } };
    const detach = vi.fn();
    const attachTitlebar = vi.fn(() => detach);
    hostWindow.__MEIVA_APP__ = { attachTitlebar };
    try {
      const { unmount } = wrap(<AgentSidebar {...handlers} />);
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
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.queryByLabelText("Close sidebar")).toBeNull();
  });

  it("mobileOpen=true → renders overlay + close button", () => {
    state.mobileSidebarOpen = true;
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.getByLabelText("Close sidebar")).toBeTruthy();
  });

  it("click close X → setMobileSidebarOpen(false)", () => {
    state.mobileSidebarOpen = true;
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(screen.getByLabelText("Close sidebar"));
    expect(useStore.getState().mobileSidebarOpen).toBe(false);
  });

  it("drawer body renders the roster as real rows", () => {
    state.mobileSidebarOpen = true;
    state.agents = [makeAgent({ agent_id: 11 })];
    wrap(<AgentSidebar {...handlers} />);
    expect(queryRow(11)).toBeTruthy();
    expect(rowItem(11).querySelector("button")).toBe(rowButton(11));
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
  });

  it("drawer header keeps create and search", async () => {
    state.mobileSidebarOpen = true;
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.queryByRole("button", { name: "Show all agents" })).toBeNull();
    expect(screen.getByRole("button", { name: "Search agents" })).toBeTruthy();
    fireEvent.click(screen.getByTestId("sidebar-create"));
    const spawn = screen.getByRole<HTMLButtonElement>("button", { name: "Create" });
    await waitFor(() => expect(spawn.disabled).toBe(false));
    fireEvent.click(spawn);
    await waitFor(() => expect(handlers.onSpawn).toHaveBeenCalled());
  });
});

describe("SidebarBody empty / tree / spawning placeholder", () => {
  it("agents empty + no pending → empty state (no list items)", () => {
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.queryAllByRole("listitem")).toHaveLength(0);
  });

  it("empty roster → the body says so and offers a full-width create button", async () => {
    wrap(<AgentSidebar {...handlers} />);
    expect(await screen.findByText(/No visible agents/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /hidden agents/i }));
    expect(useStore.getState().settingsModal).toEqual({
      open: true,
      anchor: "display-sidebar",
      scheduleId: null,
    });
    // meiva:note
    // The CTA opens the same form as the header's +.
    // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
    expect(screen.queryByRole("button", { name: "Create" })).toBeNull();
    fireEvent.click(screen.getByTestId("sidebar-create-cta"));
    expect(await screen.findByRole("button", { name: "Create" })).toBeTruthy();
  });

  it("the list body carries no spawn bar and no display toolbar", () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.queryByRole("button", { name: "Create" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Show hidden agents" })).toBeNull();
    expect(screen.queryByText("Tree")).toBeNull();
  });

  it("agents non-empty → renders tree (one row per agent)", () => {
    state.agents = [
      makeAgent({ agent_id: 1, label: "first" }),
      makeAgent({ agent_id: 2, label: "second" }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    expect(rowButton(1).textContent).toContain("#1 · first");
    expect(rowButton(2).textContent).toContain("#2 · second");
  });

  it("tree mode + roster still loading with live rows present → one spinner, no tree rows (no hierarchy flip)", () => {
    state.isLoading = true;
    state.agents = [
      makeAgent({ agent_id: 1, label: "first" }),
      makeAgent({ agent_id: 2, label: "second" }),
    ];
    const { container } = wrap(<AgentSidebar {...handlers} />);
    expect(screen.getByRole("status", { name: "Loading agents…" })).toBeTruthy();
    expect(screen.queryByText("Loading agents…")).toBeNull();
    expect(container.querySelectorAll(".animate-pulse")).toHaveLength(0);
    expect(screen.queryByText(/#1 · first/)).toBeNull();
    expect(screen.queryByText(/#2 · second/)).toBeNull();
  });

  it("pendingSpawnCount=2 → renders 2 SpawningRows, quiet by default (no motion)", () => {
    state.pendingSpawnCount = 2;
    wrap(<AgentSidebar {...handlers} />);
    const placeholders = screen.getAllByTestId("spawning-row");
    expect(placeholders).toHaveLength(2);
    for (const row of placeholders) {
      expect(row.querySelector(".animate-spin, .animate-pulse")).toBeNull();
    }
  });

  it("has pending → activeId masked to null, real rows lose active highlight", () => {
    state.agents = [makeAgent({ agent_id: 5 })];
    state.activeId = 5;
    state.pendingSpawnCount = 1;
    wrap(<AgentSidebar {...handlers} />);
    expect(Boolean(rowButton(5).closest(".agent-row-pill-active"))).toBe(false);
  });

  it("no pending + activeId=5 → the row carries the active highlight", () => {
    state.agents = [makeAgent({ agent_id: 5 })];
    state.activeId = 5;
    wrap(<AgentSidebar {...handlers} />);
    expect(Boolean(rowButton(5).closest(".agent-row-pill-active"))).toBe(true);
  });

  it("agent in pendingActions → the row shows its restarting spinner", () => {
    state.agents = [makeAgent({ agent_id: 7 })];
    state.pendingActions = { 7: "restarting" };
    wrap(<AgentSidebar {...handlers} />);
    const spinner = rowItem(7).querySelector(".animate-spin");
    expect(spinner).not.toBeNull();
    expect(spinner?.getAttribute("class")).toContain("text-muted-foreground");
  });
});

describe("tree nesting", () => {
  it("fork child nests under its source in the tree", () => {
    state.agents = [
      makeAgent({ agent_id: 1, spawner: "user" }),
      makeAgent({ agent_id: 2, spawner: "user", fork_source_agent_id: 1 }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    expect(treeGuideDepths(1)).toEqual([]);
    expect(treeGuideDepths(2)).toEqual([0]);
  });
});

describe("handleSelect and lifecycle forwarding", () => {
  it("click row → activeId lands in the store and the drawer closes", () => {
    state.agents = [makeAgent({ agent_id: 3 })];
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(rowButton(3));
    expect(useStore.getState().activeId).toBe(3);
    expect(useStore.getState().mobileSidebarOpen).toBe(false);
  });

  it("row menu Restart fires one click with the fixed message → onRestart, and Fork → onFork with no prompt", async () => {
    state.agents = [makeAgent({ agent_id: 4 })];
    wrap(<AgentSidebar {...handlers} />);
    openRowMenu(4);
    fireEvent.click(await screen.findByText("Restart"));
    expect(handlers.onRestart).toHaveBeenCalledWith(4, "Restarted from the web console.");
    openRowMenu(4);
    fireEvent.click(await screen.findByText("Fork"));
    expect(handlers.onFork).toHaveBeenCalledWith(4, undefined);
  });

  it("rename in place → transport.patchAgentLabel(id, label) called", async () => {
    state.agents = [makeAgent({ agent_id: 9 })];
    const { container } = wrap(<AgentSidebar {...handlers} />);
    expect(container.querySelector("ul")?.classList.contains("px-1.5")).toBe(true);
    fireEvent.doubleClick(screen.getByText("#9"));
    const field = screen.getByLabelText("Rename agent 9");
    fireEvent.change(field, { target: { value: "new-label" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(transport.patchAgentLabel).toHaveBeenCalledWith(9, "new-label"));
  });
});

describe("Manual unread", () => {
  const uuid = "0190a000-0000-7000-8000-000000000007";
  const applied = { state: "applied", seen_id: 0, manual_unread_revision: null } as const;
  it.each([false, true])("marks only the chosen agent and clears on explicit opening (mobile=%s)", async (mobile) => {
    const agents = [makeAgent({ agent_id: 7, agent_uuid: uuid }), makeAgent({ agent_id: 8 })];
    const viewport = mobile ? { mobileSidebarOpen: true, media: NARROW_MEDIA } : {};
    const writeManualUnread = transport.writePublicationReadState.mockResolvedValue(applied);
    const { rerender } = wrap(<AgentSidebar {...handlers} agents={agents} />, {}, { activeId: 7, ...viewport });

    openRowMenu(7);
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark as unread" }));
    await waitFor(() => expect(writeManualUnread).toHaveBeenCalledExactlyOnceWith(uuid, { action: "mark" }, expect.any(String)));
    expect(screen.queryByRole("img", { name: "Marked as unread" })).toBeNull();

    const marked = [{ ...agents[0], manual_unread_revision: "42" }, agents[1]];
    rerender(<AgentSidebar {...handlers} agents={marked} />);
    expect(screen.getByRole("img", { name: "Marked as unread" })).toBeTruthy();
    expect(writeManualUnread).toHaveBeenCalledTimes(1);

    fireEvent.click(rowButton(7));
    await waitFor(() => expect(writeManualUnread).toHaveBeenLastCalledWith(uuid, {
      action: "clear", observed_revision: "42",
    }, expect.any(String)));
    expect(writeManualUnread).toHaveBeenCalledTimes(2);
  });

  it("awaits the roster projection when a mark is durably queued", async () => {
    transport.writePublicationReadState.mockResolvedValue({ state: "queued", operation_key: "queued" });
    wrap(<AgentSidebar {...handlers} agents={[makeAgent({ agent_id: 7, agent_uuid: uuid })]} />);

    openRowMenu(7);
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark as unread" }));
    await waitFor(() => expect(transport.writePublicationReadState).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("img", { name: "Marked as unread" })).toBeNull();
    expect(useStore.getState().toast).toBeNull();
  });

  it("keeps the real attention state and exposes a permission failure through the toast", async () => {
    transport.writePublicationReadState.mockRejectedValue(new Error("Forbidden"));
    const agents = [makeAgent({ agent_id: 7, agent_uuid: uuid })];
    wrap(<AgentSidebar {...handlers} agents={agents} />);

    openRowMenu(7);
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark as unread" }));
    await waitFor(() => expect(useStore.getState().toast).toBe("Could not mark as unread"));
    expect(screen.queryByRole("img", { name: "Marked as unread" })).toBeNull();
  });
});
