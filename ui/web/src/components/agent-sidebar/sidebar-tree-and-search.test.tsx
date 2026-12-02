import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { useStore } from "@/lib/state/store";
import { transport } from "@/test-support/fake-api";

import {
  handlers,
  installMenuPolyfills,
  makeAgent,
  openRowMenu,
  rowItem,
  resetSidebarTestState,
  queryRow,
  rowOrder,
  state,
  treeGuideDepths,
  wrap,
} from "./sidebar-test-mock";


import { AgentSidebar } from "./index";

beforeAll(installMenuPolyfills);
afterEach(cleanup);
beforeEach(resetSidebarTestState);

describe("Hidden agents", () => {
  beforeEach(() => {
    state.agents = [
      makeAgent({ agent_id: 1 }),
      makeAgent({ agent_id: 2, spawner: "agent:1" }),
      makeAgent({ agent_id: 3, spawner: "agent:2", display_to_user: false, label: "Hidden reviewer" }),
      makeAgent({ agent_id: 4, spawner: "agent:3" }),
      makeAgent({ agent_id: 5, display_to_user: false }),
    ];
  });

  it("shows the visible roster and uses hidden ancestors for lineage", async () => {
    wrap(<AgentSidebar {...handlers} />);
    await screen.findByText("#2");
    expect(rowOrder()).toEqual(["1", "2", "4"]);
    expect(treeGuideDepths(4)).toEqual([0, 1]);
    expect(queryRow(3)).toBeNull();
    expect(queryRow(5)).toBeNull();
    expect(transport.listAgents).not.toHaveBeenCalled();
  });

  it("loads hidden cards and marks them even when one is selected", async () => {
    state.showHidden = true;
    wrap(<AgentSidebar {...handlers} />);
    act(() => useStore.setState({ activeId: 5 }));
    await screen.findByText("#5");
    expect(rowOrder()).toEqual(["5", "1", "2", "3", "4"]);
    expect(treeGuideDepths(4)).toEqual([0, 1, 2]);
    expect(rowItem(5).querySelector(".agent-row-pill-active [aria-label=Hidden]")).toBeTruthy();
    expect(transport.listAgents).toHaveBeenCalledWith(expect.objectContaining({
      displayToUser: false, limit: 50,
    }));
  });

  it("offers Unhide in the context menu of a hidden row", async () => {
    const onVisibility = vi.fn();
    wrap(<AgentSidebar {...handlers} onVisibility={onVisibility} />, { "display.show_hidden_agents": true });
    await screen.findByText("#3 · Hidden reviewer");
    openRowMenu(3);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Unhide" }));
    expect(onVisibility).toHaveBeenCalledWith(3, true);
  });

  it("treats a malformed stored setting as disabled", () => {
    state.userSettings["display.show_hidden_agents"] = "true";
    wrap(<AgentSidebar {...handlers} />);
    expect(rowOrder()).toEqual(["1", "2", "4"]);
    expect(transport.listAgents).not.toHaveBeenCalled();
  });

  it("offers the setting when the visible roster is empty and renders a separate confirmed-empty state", async () => {
    const view = wrap(<AgentSidebar {...handlers} agents={[]} />);
    expect(screen.getByRole("button", { name: "Show hidden agents in Settings" })).toBeTruthy();
    fireEvent.click(screen.getByLabelText("Search agents"));
    expect(screen.getByText("No visible agents. Search by label or ID.")).toBeTruthy();
    expect(transport.listAgents).not.toHaveBeenCalled();
    view.unmount();

    transport.listAgents.mockResolvedValueOnce({ agents: [], next_cursor: null });
    wrap(<AgentSidebar {...handlers} agents={[]} />, { "display.show_hidden_agents": true });
    expect(await screen.findByText("No agents yet.")).toBeTruthy();
  });

  it("loads older agents into the same tree in bounded pages", async () => {
    state.showHidden = true;
    const parent = makeAgent({ agent_id: 1, status: "idling", display_to_user: false });
    const child = makeAgent({ agent_id: 2, spawner: "agent:1", status: "idling", display_to_user: false });
    state.agents = [];
    transport.listAgents
      .mockResolvedValueOnce({ agents: [child], next_cursor: 2 })
      .mockResolvedValueOnce({ agents: [parent], next_cursor: null });
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more agents" }));
    await screen.findByText("#1");
    expect(transport.listAgents).toHaveBeenLastCalledWith(expect.objectContaining({
      displayToUser: false, limit: 50, beforeId: 2,
    }));
    expect(rowOrder()).toEqual(["1", "2"]);
    expect(treeGuideDepths(2)).toEqual([0]);
    expect(screen.queryByRole("button", { name: "Load more agents" })).toBeNull();
  });

  it("keeps visible rows and retries the hidden directory on failure", async () => {
    state.showHidden = true;
    transport.listAgents.mockRejectedValueOnce(new Error("unavailable"));
    wrap(<AgentSidebar {...handlers} />);
    const retry = await screen.findByRole("button", { name: "Retry loading agents" });
    expect(queryRow(1)).toBeTruthy();
    fireEvent.click(retry);
    expect(await screen.findByText("#5")).toBeTruthy();
  });

  it.each([
    ["hidden reviewer", 3],
    ["#5", 5],
  ])("searches the full directory for %s with the toggle off", async (query, id) => {
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: query } });
    const result = await screen.findByTestId(`overlay-result-${id}`);
    expect(result.querySelector('[aria-label="Hidden"]')).toBeTruthy();
    fireEvent.click(result);
    expect(useStore.getState().activeId).toBe(id);
    expect(transport.listAgents).toHaveBeenLastCalledWith(expect.objectContaining({ query, displayToUser: undefined }));
    expect(queryRow(id)).toBeNull();
  });

  it("keeps fork lineage and descending sibling order with stored flat and sort preferences", () => {
    state.userSettings = {
      "display.sidebar_view_mode": "flat",
      "display.sidebar_sort": { key: "id", dir: "asc" },
    };
    state.agents = [
      makeAgent({ agent_id: 1 }),
      makeAgent({ agent_id: 2, fork_source_agent_id: 1 }),
      makeAgent({ agent_id: 3 }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    expect(rowOrder()).toEqual(["3", "1", "2"]);
    expect(treeGuideDepths(2)).toEqual([0]);
    expect(screen.queryByRole("button", { name: "Sidebar settings" })).toBeNull();
  });
});

describe("Header layout + search overlay (task #723)", () => {
  it("expanded header: search, create, and collapse", () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    const header = screen.getByText("Meiva").closest("header")!;
    const labels = Array.from(header.querySelectorAll("button")).map((b) =>
      b.getAttribute("aria-label"),
    );
    expect(labels.filter(Boolean)).toEqual([
      "Search agents",
      "Create agent",
      "Hide sidebar",
    ]);
  });
  it("clicking the search button opens the floating overlay", () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.queryByLabelText("Search agent")).toBeNull();
    fireEvent.click(screen.getByLabelText("Search agents"));
    expect(screen.getByLabelText("Search agent")).toBeTruthy();
  });
  it("typing pushes the query to the store; picking a result selects + closes", async () => {
    state.agents = [
      makeAgent({ agent_id: 1, label: "alpha" }),
      makeAgent({ agent_id: 2, label: "beta" }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    expect(screen.getByTestId("overlay-result-1")).toBeTruthy();
    expect(screen.getByTestId("overlay-result-2")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Search agent"), { target: { value: "beta" } });
    expect(useStore.getState().searchQuery).toBe("beta");
    fireEvent.click(await screen.findByTestId("overlay-result-2"));
    expect(useStore.getState().activeId).toBe(2);
    expect(screen.queryByLabelText("Search agent")).toBeNull();
  });
  it("Esc closes the overlay", () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByLabelText("Search agent")).toBeNull();
  });
  it("clicking the dimmed backdrop closes the overlay", () => {
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    fireEvent.click(screen.getByTestId("search-overlay-backdrop"));
    expect(screen.queryByLabelText("Search agent")).toBeNull();
  });
  it("mount with sidebarCollapsed=true preserves the active session choice", () => {
    state.sidebarCollapsed = true;
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    expect(transport.putSetting).not.toHaveBeenCalledWith(
      "display.sidebar_collapsed",
      expect.anything(),
    );
  });
});

describe("Search is overlay-only (task #750: sidebar list is NOT filtered)", () => {
  it("searchQuery empty → sidebar shows all agents", () => {
    state.searchQuery = "";
    state.agents = [
      makeAgent({ agent_id: 1, label: "alpha" }),
      makeAgent({ agent_id: 2, label: "beta" }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    expect(queryRow(1)).not.toBeNull();
    expect(queryRow(2)).not.toBeNull();
  });
  it("searchQuery matches a label → sidebar still shows every agent", () => {
    state.searchQuery = "alpha";
    state.agents = [
      makeAgent({ agent_id: 1, label: "alpha" }),
      makeAgent({ agent_id: 2, label: "beta" }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    expect(queryRow(1)).not.toBeNull();
    expect(queryRow(2)).not.toBeNull();
  });
  it("searchQuery matches an id → sidebar still shows every agent", () => {
    state.searchQuery = "2";
    state.agents = [
      makeAgent({ agent_id: 1, label: "alpha" }),
      makeAgent({ agent_id: 2, label: "beta" }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    expect(queryRow(1)).not.toBeNull();
    expect(queryRow(2)).not.toBeNull();
  });
  it("searchQuery matches nothing → sidebar still shows every agent", () => {
    state.searchQuery = "nonexistent";
    state.agents = [makeAgent({ agent_id: 1 })];
    wrap(<AgentSidebar {...handlers} />);
    expect(queryRow(1)).not.toBeNull();
  });
  it("overlay results are agent-id DESCENDING (task #750)", () => {
    state.agents = [
      makeAgent({ agent_id: 1, label: "alpha" }),
      makeAgent({ agent_id: 3, label: "gamma" }),
      makeAgent({ agent_id: 2, label: "beta" }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    const results = screen
      .getAllByTestId(/^overlay-result-/)
      .map((el) => Number(el.getAttribute("data-testid")!.replace("overlay-result-", "")));
    expect(results).toEqual([3, 2, 1]);
  });
  it("overlay row shows `#id · label`, matching sidebar rows (task #750)", () => {
    state.agents = [makeAgent({ agent_id: 7, label: "worker" })];
    wrap(<AgentSidebar {...handlers} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    expect(screen.getByTestId("overlay-result-7").textContent).toContain("#7 · worker");
  });
});

describe("no aggregate attention count in the header", () => {
  it("agents with pending questions add no cross-agent count or link to the header", () => {
    state.agents = [
      makeAgent({ agent_id: 1, has_pending_question: true }),
      makeAgent({ agent_id: 2, has_pending_question: true }),
    ];
    wrap(<AgentSidebar {...handlers} />);
    expect(screen.queryByRole("link", { name: /^\d+$/ })).toBeNull();
  });
});

describe("stable ID ordering (RCS: no resort on status / activity change)", () => {
  it("status + last_active_at changes never reorder rows under the default sort", () => {
    state.agents = [
      makeAgent({ agent_id: 1, status: "idling", last_active_at: "2026-05-15T03:00:00Z" }),
      makeAgent({ agent_id: 2, status: "idling", last_active_at: "2026-05-15T02:00:00Z" }),
      makeAgent({ agent_id: 3, status: "idling", last_active_at: "2026-05-15T01:00:00Z" }),
    ];
    const view = wrap(<AgentSidebar {...handlers} />);
    expect(rowOrder()).toEqual(["3", "2", "1"]);
    state.agents = [
      makeAgent({ agent_id: 1, status: "running", last_active_at: "2026-05-16T00:00:00Z" }),
      makeAgent({ agent_id: 2, status: "idling", last_active_at: "2026-05-15T02:00:00Z" }),
      makeAgent({ agent_id: 3, status: "idling", last_active_at: "2026-05-15T01:00:00Z" }),
    ];
    view.rerender(<AgentSidebar {...handlers} />);
    expect(rowOrder()).toEqual(["3", "2", "1"]);
  });
});
