import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { LiveConversationLink } from "@/lib/contracts/types";
import { useStore } from "@/lib/state/store";

import {
  handlers,
  installMenuPolyfills,
  NARROW_MEDIA,
  resetSidebarTestState,
  state,
  wrap,
} from "./sidebar-test-mock";

import { AgentSidebar } from "./index";

beforeAll(installMenuPolyfills);
afterEach(cleanup);
beforeEach(resetSidebarTestState);

const ROSTER: readonly LiveConversationLink[] = [
  { agent: "0190a000-0000-7000-8000-000000000001", alias: "1", label: "alpha" },
  { agent: "0190a000-0000-7000-8000-000000000002", alias: "2", label: "beta" },
];

function overlay() {
  return within(screen.getByRole("dialog", { name: "Search agents" }));
}

describe("Header layout + search overlay", () => {
  it("expanded header: search and new agent when onCollapse is omitted", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} />);
    const header = screen.getByText("Meiva").closest("header")!;
    const labels = Array.from(header.querySelectorAll("button")).map((b) =>
      b.getAttribute("aria-label"),
    );
    expect(labels.filter(Boolean)).toEqual(["Search agents", "New agent"]);
    const createBtn = screen.getByTestId("sidebar-create");
    expect(createBtn.textContent).toBe("");
    expect(createBtn.getAttribute("aria-pressed")).toBeNull();
  });
  it("desktop header renders collapse button when onCollapse is passed and calls it", () => {
    const onCollapse = vi.fn();
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} onCollapse={onCollapse} />);
    const header = screen.getByText("Meiva").closest("header")!;
    const labels = Array.from(header.querySelectorAll("button")).map((b) =>
      b.getAttribute("aria-label"),
    );
    expect(labels.filter(Boolean)).toEqual(["Search agents", "New agent", "Hide sidebar"]);
    fireEvent.click(screen.getByTestId("sidebar-collapse"));
    expect(onCollapse).toHaveBeenCalledTimes(1);
  });
  it("clicking the + button opens New Agent view without highlighting the button", () => {
    useStore.setState({ activeId: 1 });
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} onCollapse={vi.fn()} />);
    const createBtn = screen.getByTestId("sidebar-create");
    const idleClass = createBtn.className;
    fireEvent.click(createBtn);
    expect(useStore.getState().creatingAgent).toBe(true);
    expect(createBtn.className).toBe(idleClass);
    expect(createBtn.getAttribute("aria-pressed")).toBeNull();
    expect(screen.getByRole("button", { name: "#1 · alpha" }).getAttribute("aria-current")).toBeNull();
  });
  it("mobile drawer does not render the desktop collapse button", () => {
    state.media = NARROW_MEDIA;
    state.mobileSidebarOpen = true;
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} onCollapse={vi.fn()} />);
    expect(screen.queryByTestId("sidebar-collapse")).toBeNull();
    expect(screen.getByTestId("sidebar-create")).toBeTruthy();
    expect(screen.getByLabelText("Close sidebar")).toBeTruthy();
  });
  it("clicking the search button opens the floating overlay", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} />);
    expect(screen.queryByLabelText("Search agent")).toBeNull();
    fireEvent.click(screen.getByLabelText("Search agents"));
    expect(screen.getByLabelText("Search agent")).toBeTruthy();
  });
  it("typing pushes the query to the store; picking a result selects + closes", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    expect(overlay().getByRole("button", { name: "#1 · alpha" })).toBeTruthy();
    expect(overlay().getByRole("button", { name: "#2 · beta" })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Search agent"), { target: { value: "beta" } });
    expect(useStore.getState().searchQuery).toBe("beta");
    expect(overlay().queryByRole("button", { name: "#1 · alpha" })).toBeNull();
    fireEvent.click(overlay().getByRole("button", { name: "#2 · beta" }));
    expect(useStore.getState().activeId).toBe(2);
    expect(screen.queryByLabelText("Search agent")).toBeNull();
  });
  it("a query that matches nothing says so", () => {
    state.searchQuery = "nonexistent";
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    expect(overlay().queryByRole("button", { name: /^#/ })).toBeNull();
    expect(overlay().getByText(/nonexistent/)).toBeTruthy();
  });
  it("Esc closes the overlay", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByLabelText("Search agent")).toBeNull();
  });
  it("clicking the dimmed backdrop closes the overlay", () => {
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} />);
    fireEvent.click(screen.getByLabelText("Search agents"));
    fireEvent.click(screen.getByTestId("search-overlay-backdrop"));
    expect(screen.queryByLabelText("Search agent")).toBeNull();
  });
});

describe("Search is overlay-only (sidebar list is NOT filtered)", () => {
  it.each(["", "alpha", "2", "nonexistent"])("searchQuery %j → sidebar still shows every agent", (query) => {
    state.searchQuery = query;
    wrap(<AgentSidebar {...handlers} liveAgents={ROSTER} />);
    expect(screen.getByRole("button", { name: "#1 · alpha" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "#2 · beta" })).toBeTruthy();
  });
});
