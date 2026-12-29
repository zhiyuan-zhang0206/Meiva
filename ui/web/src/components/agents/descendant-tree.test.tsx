import { act, cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { DescendantNode } from "@/lib/agents/descendants";
import type { AgentUuid } from "@/lib/contracts/types";
import { renderWithProviders } from "@/test-support/render";

import { DescendantTree } from "./descendant-tree";

const HELPER: DescendantNode = {
  key: "helper",
  label: "Observed helper",
  working: false,
  harness: "claude_code",
  shellsCount: 2,
  schedulesCount: 1,
  shells: [
    { task_id: "a", kind: "shell", source: "harness", status: "running", label: "npm run watch", started_at: null, inspectable: false },
    { task_id: "b", kind: "shell", source: "harness", status: "running", label: null, started_at: null, inspectable: false },
  ],
  schedules: [{
    id: null, external_id: "s", source: "harness", name: "Check the build", status: "scheduled",
    trigger_kind: "every", interval_seconds: 600, cron_expr: null, run_at: null, timezone: null,
    next_launch_at: null,
  }],
  children: [],
};

function openCard(node: DescendantNode): HTMLElement {
  renderWithProviders(<DescendantTree nodes={[node]} />, { wallNow: () => 0 });
  fireEvent.mouseEnter(screen.getByText("Observed helper"));
  act(() => {
    vi.runOnlyPendingTimers();
  });
  return screen.getByTestId("descendant-hover-card");
}

describe("DescendantTree hover card", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("keeps a waiting descendant active without adding an activity icon", () => {
    const card = openCard({
      ...HELPER, liveness: "active", hasLiveBackground: true,
      shellsCount: 0, schedulesCount: 0, shells: [], schedules: [],
    });
    expect(within(card).getByText("Active")).toBeTruthy();
    expect(screen.getByTestId("descendant-tree").querySelector(".agent-row-pill svg")).toBeNull();
  });

  it("names what a descendant without a conversation started and shows only its harness name", () => {
    const card = within(openCard(HELPER));
    expect(card.getByText("Claude Code")).toBeTruthy();
    expect(card.queryByText(/session/i)).toBeNull();
    expect(card.getByText("2 running shells")).toBeTruthy();
    expect(card.getByText("npm run watch")).toBeTruthy();
    expect(card.getByText("(unnamed)")).toBeTruthy();
    expect(card.getByText("1 active schedule")).toBeTruthy();
    expect(card.getByText("Check the build")).toBeTruthy();
  });

  it("leaves the names to the dock of a descendant that has a conversation", () => {
    const agent = "0190a000-0000-7000-8000-00000045a333" as AgentUuid;
    const card = within(openCard({ ...HELPER, agent }));
    expect(card.getByText("Claude Code")).toBeTruthy();
    expect(card.queryByText(/session/i)).toBeNull();
    expect(card.getByText("1 active schedule")).toBeTruthy();
    expect(card.queryByText("npm run watch")).toBeNull();
    expect(card.queryByText("Check the build")).toBeNull();
  });

  it("omits the descendant badge on parent rows whose children are already listed", () => {
    const parentAgent = "0190a000-0000-7000-8000-00000045a334" as AgentUuid;
    const child: DescendantNode = {
      ...HELPER,
      key: "child-1",
      label: "Child worker",
      shellsCount: 0,
      schedulesCount: 0,
      shells: [],
      schedules: [],
      children: [],
    };
    const parent: DescendantNode = {
      ...HELPER,
      key: parentAgent,
      agent: parentAgent,
      label: "Parent worker",
      shellsCount: 1,
      schedulesCount: 1,
      children: [child],
    };
    renderWithProviders(<DescendantTree nodes={[parent]} onInspect={vi.fn()} />, { wallNow: () => 0 });
    const tree = within(screen.getByTestId("descendant-tree"));
    expect(tree.getByText("Parent worker")).toBeTruthy();
    expect(tree.getByText("Child worker")).toBeTruthy();
    expect(tree.getByRole("button", { name: "1 running shell" })).toBeTruthy();
    expect(tree.getByRole("button", { name: "1 active schedule" })).toBeTruthy();
    expect(tree.queryByTestId("activity-count")).toBeNull();
    expect(tree.queryByRole("button", { name: /active descendant/i })).toBeNull();
    expect(tree.queryByText(/active descendant/i)).toBeNull();
  });
});
